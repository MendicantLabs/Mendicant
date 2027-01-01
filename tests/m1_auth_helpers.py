"""Local helpers for Track 1 M1 security, SSE, and system API tests."""

from __future__ import annotations

import asyncio
import os
import socket
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI

from mendicant import __version__
from mendicant.api.app import create_app
from mendicant.db.base import make_engine, session_factory as make_session_factory
from mendicant.db.migrate import upgrade_database
from mendicant.db.seed import ensure_setup_token

STRONG_PASSWORD = "Mendicant-Str0ng!Passphrase42"
NEW_PASSWORD = "V3ry-Diff3rent!Phrase98765"
TEST_SECRET_KEY = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


async def fresh_migrated_db(directory: Path, name: str = "app.db") -> str:
    directory.mkdir(parents=True, exist_ok=True)
    db_file = directory / name
    url = f"sqlite+aiosqlite:///{db_file.as_posix()}"
    await asyncio.to_thread(upgrade_database, url)
    return url


def url_to_db_file(url: str) -> Path:
    return Path(url.split("sqlite+aiosqlite:///", 1)[1]).resolve()


def make_asgi_client(app: FastAPI, *, base_url: str = "http://localhost:8787", ip: str = "127.0.0.1") -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=True, client=(ip, 41000))
    return httpx.AsyncClient(transport=transport, base_url=base_url, timeout=10.0)


def csrf_header(client: httpx.AsyncClient) -> dict[str, str]:
    token = next((c.value for c in list(client.cookies.jar)[::-1] if c.name == "mendicant_csrf"), "")
    return {"X-CSRF-Token": token}


async def do_setup(
    client: httpx.AsyncClient,
    token: str,
    *,
    password: str = STRONG_PASSWORD,
    field: str = "token",
    username: str | None = None,
) -> httpx.Response:
    body: dict[str, Any] = {field: token, "password": password}
    if username is not None:
        body["username"] = username
    return await client.post("/api/setup", json=body)


@asynccontextmanager
async def authed_asgi_context(
    directory: Path,
    *,
    name: str = "app.db",
    password: str = STRONG_PASSWORD,
    ip: str = "127.0.0.1",
    secret_key: str = TEST_SECRET_KEY,
    field: str = "token",
) -> AsyncIterator[tuple[FastAPI, httpx.AsyncClient, str, str]]:
    os.environ["MENDICANT_SECRET_KEY"] = secret_key
    url = await fresh_migrated_db(directory, name)
    engine = make_engine(url)
    sf = make_session_factory(engine)
    try:
        token_path = await ensure_setup_token(sf)
        token = token_path.read_text(encoding="utf-8").strip()
        app = create_app(url)
        async with app.router.lifespan_context(app):
            client = make_asgi_client(app, ip=ip)
            async with client:
                resp = await do_setup(client, token, password=password, field=field)
                assert resp.status_code == 200, resp.text
                yield app, client, url, password
    finally:
        await engine.dispose()


class SSEBlockReader:
    """Chunk-based SSE block reader robust to arbitrary network chunk splits."""

    def __init__(self, response: httpx.Response) -> None:
        self.response = response
        self._iter = response.aiter_bytes().__aiter__()
        self._buf = bytearray()

    async def next_block(self, timeout: float = 5.0) -> str:
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            idx = self._buf.find(b"\n\n")
            if idx >= 0:
                raw = bytes(self._buf[:idx]).decode("utf-8")
                del self._buf[: idx + 2]
                return raw
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise TimeoutError("timed out waiting for SSE block")
            chunk = await asyncio.wait_for(self._iter.__anext__(), timeout=remaining)
            self._buf.extend(chunk)

    async def next_event_block(self, timeout: float = 5.0) -> tuple[str, int | None, str, dict[str, Any]]:
        import json

        while True:
            block = await self.next_block(timeout=timeout)
            if block.startswith(":"):
                continue
            fields: dict[str, list[str]] = {}
            for line in block.splitlines():
                if ":" not in line:
                    continue
                key, val = line.split(":", 1)
                fields.setdefault(key.strip(), []).append(val.lstrip())
            event = (fields.get("event") or ["message"])[-1]
            raw_id = (fields.get("id") or [None])[-1]
            data_raw = "\n".join(fields.get("data") or [""])
            data = json.loads(data_raw) if data_raw else {}
            return event, (int(raw_id) if raw_id is not None else None), data_raw, data


@asynccontextmanager
async def run_uvicorn_server(db_url: str, *, env_extra: dict[str, str] | None = None) -> AsyncIterator[str]:
    port = free_port()
    script = (
        "import asyncio, sys, uvicorn\n"
        "from mendicant.api.app import create_app\n"
        "url, port = sys.argv[1], int(sys.argv[2])\n"
        "app = create_app(url)\n"
        "cfg = uvicorn.Config(app, host='127.0.0.1', port=port, log_level='warning', workers=1)\n"
        "asyncio.run(uvicorn.Server(cfg).serve())\n"
    )
    env = dict(os.environ)
    env["MENDICANT_SECRET_KEY"] = env.get("MENDICANT_SECRET_KEY") or TEST_SECRET_KEY
    if env_extra:
        env.update(env_extra)
    repo_root = str(Path(__file__).resolve().parents[1])
    env["PYTHONPATH"] = repo_root + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")

    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        script,
        db_url,
        str(port),
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    base_url = f"http://127.0.0.1:{port}"
    try:
        deadline = asyncio.get_running_loop().time() + 20.0
        ready = False
        async with httpx.AsyncClient(base_url=base_url, timeout=2.0, trust_env=False) as probe:
            while asyncio.get_running_loop().time() < deadline:
                if proc.returncode is not None:
                    break
                try:
                    resp = await probe.get("/api/ready")
                    if resp.status_code == 200 and resp.json().get("ready") is True:
                        ready = True
                        break
                except (httpx.HTTPError, OSError):
                    pass
                await asyncio.sleep(0.1)
        if not ready:
            proc.kill()
            _, stderr = await proc.communicate()
            raise RuntimeError(f"uvicorn server failed to become ready: {stderr.decode('utf-8', 'replace')}")
        yield base_url
    finally:
        if proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=10)
            except asyncio.TimeoutError:
                proc.kill()
                await asyncio.wait_for(proc.wait(), timeout=5)



__all__ = [
    "STRONG_PASSWORD",
    "NEW_PASSWORD",
    "TEST_SECRET_KEY",
    "__version__",
    "free_port",
    "fresh_migrated_db",
    "url_to_db_file",
    "make_asgi_client",
    "csrf_header",
    "do_setup",
    "authed_asgi_context",
    "SSEBlockReader",
    "run_uvicorn_server",
]
