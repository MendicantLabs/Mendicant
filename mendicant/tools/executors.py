"""Subprocess executor abstraction and guarded local process-group executor."""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import signal
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from sqlalchemy.engine import make_url

from mendicant.db.base import default_data_dir
from mendicant.security.env import is_blocked_env_key


@dataclass
class ExecutorResult:
    argv: list[str]
    exit_code: int | None
    stdout: bytes
    stderr: bytes
    duration_ms: float
    timed_out: bool = False
    truncated: bool = False
    cancelled: bool = False


class LocalExecutorDisabledError(RuntimeError):
    pass


class SandboxUnavailableError(RuntimeError):
    pass


class ExecutorBackend(Protocol):
    async def run_argv(
        self,
        argv: list[str],
        *,
        cwd: Path | None = None,
        env: dict | None = None,
        timeout_s: float = 120.0,
        max_output_bytes: int = 40 * 1024 * 1024,
        shell: bool = False,
        cancel_event: asyncio.Event | None = None,
    ) -> ExecutorResult: ...

    async def which(self, binary: str) -> bool: ...


def data_dir_for_session_factory(session_factory: Any) -> Path:
    """Derive data dir from the bound SQLite database parent, never a shared global."""
    bind = None
    if session_factory is not None:
        kw = getattr(session_factory, "kw", None)
        if isinstance(kw, dict):
            bind = kw.get("bind")
        if bind is None:
            bind = getattr(session_factory, "bind", None)
    database = None
    if bind is not None:
        url = getattr(bind, "url", bind)
        database = getattr(url, "database", None)
        if database is None and isinstance(url, str):
            try:
                database = make_url(url).database
            except Exception:
                database = None
    if database and database != ":memory:":
        return Path(database).expanduser().resolve().parent
    return default_data_dir()


def workspace_root_for(engagement_id: str | None, data_dir: Path | None = None) -> Path:
    """Return `<data_dir>/workspaces/<engagement_id or _standalone>` safely contained."""
    base = Path(data_dir).expanduser().resolve() if data_dir else default_data_dir()
    if engagement_id is None or engagement_id == "" or engagement_id == "standalone":
        eng_key = "_standalone"
    else:
        raw = str(engagement_id)
        import re

        eng_key = raw if re.fullmatch(r"[A-Za-z0-9_-]+", raw) else "id_" + __import__("hashlib").sha256(raw.encode()).hexdigest()[:24]
    return (base / "workspaces" / eng_key).resolve()


def _clean_local_env(workspace_root: Path, extra: dict | None) -> dict[str, str]:
    tmp_dir = workspace_root / ".tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    clean = {
        "PATH": os.environ.get("PATH") or "/usr/local/bin:/usr/bin:/bin",
        "HOME": str(workspace_root),
        "LANG": "C.UTF-8",
        "TMPDIR": str(tmp_dir),
    }
    for key, val in (extra or {}).items():
        k = str(key)
        if not k or "\0" in k or "=" in k:
            continue
        # H-05: shared blocklist predicate -- interpreter/loader injection
        # vars (BASH_ENV, PYTHONPATH, NODE_OPTIONS, DYLD_*, LD_*) and app
        # config (MENDICANT_*, DATABASE_URL). API keys are preserved.
        if is_blocked_env_key(k):
            continue
        clean[k] = str(val)
    return clean


def _kill_process_group(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        try:
            proc.kill()
        except ProcessLookupError:
            pass


class LocalProcessExecutor:
    """Dev-only local process executor. Disabled by default; never uses a shell."""


    def __init__(self, *, allow_local: bool = False, workspace_root: Path | None = None) -> None:
        self.allow_local = bool(allow_local)
        self.workspace_root = (
            Path(workspace_root).expanduser().resolve() if workspace_root else workspace_root_for(None)
        )

    async def which(self, binary: str) -> bool:
        if not binary:
            return False
        if "/" in binary:
            p = Path(binary)
            return p.is_file() and os.access(p, os.X_OK)
        return shutil.which(binary) is not None

    async def run_argv(
        self,
        argv: list[str],
        *,
        cwd: Path | None = None,
        env: dict | None = None,
        timeout_s: float = 120.0,
        max_output_bytes: int = 40 * 1024 * 1024,
        shell: bool = False,
        cancel_event: asyncio.Event | None = None,
    ) -> ExecutorResult:
        if not self.allow_local:
            raise LocalExecutorDisabledError("local dev-only executor is disabled in production configuration")
        if not argv or not all(isinstance(a, str) and "\0" not in a for a in argv):
            raise ValueError("argv must be a non-empty list of strings without NUL bytes")
        root_resolved = self.workspace_root.resolve()
        cwd_path = Path(cwd).expanduser().resolve() if cwd is not None else root_resolved
        if not cwd_path.is_relative_to(root_resolved):
            raise ValueError("cwd escapes workspace root")
        cwd_path.mkdir(parents=True, exist_ok=True)
        try:
            cwd_path.chmod(0o700)
        except OSError:
            pass
        clean_env = _clean_local_env(cwd_path, env)
        cap = max(1024, int(max_output_bytes or 40 * 1024 * 1024))
        start = time.monotonic()
        proc = await asyncio.create_subprocess_exec(
            *list(argv),
            cwd=str(cwd_path),
            env=clean_env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        state = {"used": 0, "truncated": False}
        out_chunks: list[bytes] = []
        err_chunks: list[bytes] = []

        async def _reader(stream, sink: list[bytes]) -> None:
            while True:
                chunk = await stream.read(65536)
                if not chunk:
                    break
                room = cap - state["used"]
                if room > 0:
                    keep = chunk[:room]
                    sink.append(keep)
                    state["used"] += len(keep)
                    if len(keep) < len(chunk):
                        state["truncated"] = True
                else:
                    state["truncated"] = True

        readers = [
            asyncio.create_task(_reader(proc.stdout, out_chunks)),
            asyncio.create_task(_reader(proc.stderr, err_chunks)),
        ]

        async def _wait_all():
            await asyncio.gather(*readers)
            return await proc.wait()

        timed_out = False
        cancelled = False
        wait_task = asyncio.create_task(_wait_all())
        cancel_task = asyncio.create_task(cancel_event.wait()) if cancel_event is not None else None

        async def _reap_after_kill() -> None:
            _kill_process_group(proc)
            with contextlib.suppress(Exception):
                await asyncio.wait_for(proc.wait(), timeout=5.0)
            for t in readers:
                if not t.done():
                    t.cancel()
            await asyncio.gather(*readers, return_exceptions=True)
            if not wait_task.done():
                wait_task.cancel()
            with contextlib.suppress(BaseException):
                await wait_task

        try:
            watch = {wait_task} | ({cancel_task} if cancel_task is not None else set())
            done, _pending = await asyncio.wait(
                watch, timeout=max(0.1, float(timeout_s)), return_when=asyncio.FIRST_COMPLETED
            )
            if cancel_task is not None and cancel_task in done:
                cancelled = True
                await _reap_after_kill()
                rc = proc.returncode
            elif wait_task in done:
                rc = await wait_task
            else:
                raise asyncio.TimeoutError()
        except asyncio.TimeoutError:
            timed_out = True
            await _reap_after_kill()
            rc = proc.returncode
        except asyncio.CancelledError:
            _kill_process_group(proc)
            with contextlib.suppress(Exception):
                await asyncio.wait_for(asyncio.shield(proc.wait()), timeout=5.0)
            for t in readers:
                t.cancel()
            await asyncio.gather(*readers, return_exceptions=True)
            if not wait_task.done():
                wait_task.cancel()
            raise
        except BaseException:
            await _reap_after_kill()
            raise
        finally:
            if cancel_task is not None and not cancel_task.done():
                cancel_task.cancel()
                with contextlib.suppress(BaseException):
                    await cancel_task
        duration_ms = (time.monotonic() - start) * 1000.0
        return ExecutorResult(
            argv=list(argv),
            exit_code=rc if rc is not None else proc.returncode,
            stdout=b"".join(out_chunks),
            stderr=b"".join(err_chunks),
            duration_ms=duration_ms,
            timed_out=timed_out,
            truncated=bool(state["truncated"]),
            cancelled=cancelled,
        )


__all__ = [
    "ExecutorBackend",
    "ExecutorResult",
    "LocalExecutorDisabledError",
    "LocalProcessExecutor",
    "SandboxUnavailableError",
    "data_dir_for_session_factory",
    "workspace_root_for",
]
