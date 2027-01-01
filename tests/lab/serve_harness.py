"""Reusable real-process server, authenticated HTTP, and SSE test harness for M1 E2E gates."""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import subprocess
import sys
from pathlib import Path
from typing import Any, Awaitable, Callable

import httpx

PROJECT_ROOT = Path(__file__).resolve().parents[2]


class AuthedClient:
    """Async httpx wrapper automatically attaching current double-submit CSRF header."""

    def __init__(self, base_url: str, *, timeout: float = 15.0, cookies: dict[str, str] | None = None) -> None:
        self.client = httpx.AsyncClient(base_url=base_url, timeout=timeout, cookies=cookies or {})

    @property
    def cookies(self) -> httpx.Cookies:
        return self.client.cookies

    def csrf_headers(self) -> dict[str, str]:
        token = self.client.cookies.get("mendicant_csrf") or ""
        return {"X-CSRF-Token": token} if token else {}

    async def request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        headers = dict(kwargs.pop("headers", {}) or {})
        if method.upper() in ("POST", "PUT", "PATCH", "DELETE"):
            for k, v in self.csrf_headers().items():
                headers.setdefault(k, v)
        return await self.client.request(method, url, headers=headers, **kwargs)

    async def get(self, url: str, **kwargs: Any) -> httpx.Response:
        return await self.request("GET", url, **kwargs)

    async def post(self, url: str, **kwargs: Any) -> httpx.Response:
        return await self.request("POST", url, **kwargs)

    async def put(self, url: str, **kwargs: Any) -> httpx.Response:
        return await self.request("PUT", url, **kwargs)

    async def patch(self, url: str, **kwargs: Any) -> httpx.Response:
        return await self.request("PATCH", url, **kwargs)

    async def delete(self, url: str, **kwargs: Any) -> httpx.Response:
        return await self.request("DELETE", url, **kwargs)

    async def aclose(self) -> None:
        await self.client.aclose()

    async def __aenter__(self) -> "AuthedClient":
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.aclose()


class RunningServeProcess:
    """Launches real ``python -m mendicant serve`` subprocess with isolated env."""

    def __init__(
        self,
        db_file: Path,
        port: int,
        *,
        dev_local_executor: bool = True,
        extra_env: dict[str, str] | None = None,
        extra_args: list[str] | None = None,
        log_name: str = "serve.log",
    ) -> None:
        self.db_file = Path(db_file).resolve()
        self.db_dir = self.db_file.parent
        self.port = int(port)
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.dev_local_executor = bool(dev_local_executor)
        self.extra_env = dict(extra_env or {})
        self.extra_args = list(extra_args or [])
        self.log_path = self.db_dir / log_name
        self.proc: subprocess.Popen | None = None
        self._log_fh = None

    def _build_env(self) -> dict[str, str]:
        env = dict(os.environ)
        for key in ("MENDICANT_SETUP_TOKEN", "MENDICANT_DB", "MENDICANT_DATABASE_URL", "MENDICANT_FIXTURE_DB"):
            env.pop(key, None)
        env["MENDICANT_DATA_DIR"] = str(self.db_dir / "data_home")
        env.setdefault("MENDICANT_SECRET_KEY", secrets.token_hex(32))
        env["PYTHONPATH"] = str(PROJECT_ROOT)
        env.update(self.extra_env)
        return env

    async def start(self, timeout_s: float = 35.0) -> "RunningServeProcess":
        self._log_fh = open(self.log_path, "ab", buffering=0)
        cmd = [
            sys.executable,
            "-m",
            "mendicant",
            "serve",
            "--db",
            str(self.db_file),
            "--host",
            "127.0.0.1",
            "--port",
            str(self.port),
            "--log-level",
            "warning",
        ]
        if self.dev_local_executor:
            cmd.append("--dev-local-executor")
        cmd.extend(self.extra_args)
        self.proc = subprocess.Popen(
            cmd,
            cwd=str(PROJECT_ROOT),
            env=self._build_env(),
            stdout=self._log_fh,
            stderr=subprocess.STDOUT,
        )
        await self.wait_ready(timeout_s)
        return self

    def log_tail(self, chars: int = 5000) -> str:
        try:
            return self.log_path.read_text(errors="replace")[-chars:]
        except OSError:
            return ""

    async def wait_ready(self, timeout_s: float = 35.0) -> None:
        deadline = asyncio.get_running_loop().time() + timeout_s
        async with httpx.AsyncClient(timeout=2.0) as client:
            while asyncio.get_running_loop().time() < deadline:
                if self.proc is not None and self.proc.poll() is not None:
                    raise AssertionError(
                        f"mendicant serve exited early rc={self.proc.returncode}: {self.log_tail()}"
                    )
                try:
                    r = await client.get(f"{self.base_url}/api/ready")
                    if r.status_code == 200 and r.json().get("ready"):
                        return
                except Exception:
                    pass
                await asyncio.sleep(0.2)
        raise AssertionError(f"server did not become ready in {timeout_s}s: {self.log_tail()}")

    async def stop(self, *, sigkill: bool = False) -> int | None:
        if self.proc is None:
            return None
        try:
            if self.proc.poll() is None:
                if sigkill:
                    self.proc.kill()
                else:
                    self.proc.terminate()
            rc = self.proc.wait(timeout=10 if sigkill else 20)
        finally:
            if self._log_fh is not None:
                self._log_fh.close()
                self._log_fh = None
        return rc

    async def restart(self, timeout_s: float = 35.0) -> "RunningServeProcess":
        await self.stop(sigkill=True)
        self.proc = None
        return await self.start(timeout_s)

    async def __aenter__(self) -> "RunningServeProcess":
        return await self.start()

    async def __aexit__(self, *exc: Any) -> None:
        await self.stop(sigkill=False)

    def token_file_path(self) -> Path:
        primary = self.db_dir / "setup_token.txt"
        if primary.exists():
            return primary
        alt = self.db_dir / "data_home" / "setup_token.txt"
        if alt.exists():
            return alt
        matches = list(self.db_dir.rglob("setup_token.txt"))
        if matches:
            return matches[0]
        return primary

    async def setup_admin(
        self,
        *,
        username: str = "admin",
        password: str | None = None,
        timeout_s: float = 15.0,
    ) -> tuple[AuthedClient, str]:
        pw = password or ("L5-Lab-Pass-" + secrets.token_urlsafe(12))
        token = self.token_file_path().read_text(encoding="utf-8").strip()
        client = AuthedClient(self.base_url, timeout=timeout_s)
        resp = await client.post("/api/setup", json={"token": token, "username": username, "password": pw})
        assert resp.status_code == 200, f"setup failed {resp.status_code}: {resp.text}"
        return client, pw


async def poll_until(
    predicate: Callable[[], Awaitable[Any]],
    *,
    timeout_s: float = 30.0,
    interval_s: float = 0.25,
    description: str = "condition",
) -> Any:
    deadline = asyncio.get_running_loop().time() + timeout_s
    last_val: Any = None
    while asyncio.get_running_loop().time() < deadline:
        last_val = await predicate()
        if last_val:
            return last_val
        await asyncio.sleep(interval_s)
    raise AssertionError(f"timed out after {timeout_s}s waiting for {description}; last={str(last_val)[:300]}")


class SSECollector:
    """Collects real SSE frames over authenticated streaming HTTP connection."""

    def __init__(self, base_url: str, session_cookie: str, *, query: str = "") -> None:
        self.url = f"{base_url}/api/events" + (f"?{query}" if query else "")
        self.cookies = {"mendicant_session": session_cookie}
        self.events: list[dict[str, Any]] = []
        self.raw_lines: list[str] = []
        self.error: BaseException | None = None
        self._client: httpx.AsyncClient | None = None
        self._resp: httpx.Response | None = None
        self._task: asyncio.Task | None = None
        self._ready = asyncio.Event()

    async def start(self) -> "SSECollector":
        self._client = httpx.AsyncClient(timeout=httpx.Timeout(15.0, read=None))
        req = self._client.build_request("GET", self.url, cookies=self.cookies)
        self._resp = await self._client.send(req, stream=True)
        if self._resp.status_code != 200:
            body = (await self._resp.aread()).decode(errors="replace")
            await self.close()
            raise AssertionError(f"SSE connect failed status={self._resp.status_code} body={body[:300]}")
        self._task = asyncio.create_task(self._read_loop(), name="sse-collector-read")
        await asyncio.sleep(0.15)
        return self

    async def _read_loop(self) -> None:
        try:
            cur: dict[str, Any] = {}
            async for line in self._resp.aiter_lines():
                self.raw_lines.append(line)
                self._ready.set()
                if line == "":
                    if cur.get("data"):
                        data_raw = cur["data"]
                        try:
                            parsed = json.loads(data_raw)
                        except Exception:
                            parsed = data_raw
                        self.events.append(
                            {
                                "id": int(cur["id"]) if str(cur.get("id", "")).isdigit() else cur.get("id"),
                                "event": cur.get("event", "message"),
                                "data": parsed,
                            }
                        )
                    cur = {}
                    continue
                if line.startswith(":"):
                    continue
                if line.startswith("id:"):
                    cur["id"] = line[3:].strip()
                elif line.startswith("event:"):
                    cur["event"] = line[6:].strip()
                elif line.startswith("data:"):
                    piece = line[5:].lstrip()
                    cur["data"] = (cur.get("data", "") + ("\n" if "data" in cur else "") + piece)
        except asyncio.CancelledError:
            raise
        except BaseException as exc:
            self.error = exc
        finally:
            self._ready.set()

    def kinds(self) -> set[str]:
        return {e["event"] for e in self.events}

    def by_kind(self, kind: str) -> list[dict[str, Any]]:
        return [e for e in self.events if e["event"] == kind]

    def max_event_id(self) -> int:
        ids = [e["id"] for e in self.events if isinstance(e.get("id"), int)]
        return max(ids) if ids else 0

    async def wait_for_kind(
        self, kind: str, *, timeout_s: float = 10.0, predicate: Callable[[dict], bool] | None = None
    ) -> dict:
        async def _found():
            for e in self.by_kind(kind):
                if predicate is None or predicate(e):
                    return e
            return None

        return await poll_until(_found, timeout_s=timeout_s, interval_s=0.05, description=f"SSE event {kind}")

    async def close(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await asyncio.wait_for(asyncio.gather(self._task, return_exceptions=True), timeout=5.0)
            except Exception:
                pass
            self._task = None
        if self._resp is not None:
            try:
                await self._resp.aclose()
            except Exception:
                pass
            self._resp = None
        if self._client is not None:
            try:
                await self._client.aclose()
            except Exception:
                pass
            self._client = None

    async def __aenter__(self) -> "SSECollector":
        return await self.start()

    async def __aexit__(self, *exc: Any) -> None:
        await self.close()
