"""Per-task executor backend that runs tools inside the task's sandbox container."""

from __future__ import annotations

import asyncio
import re
import uuid
from pathlib import Path
from typing import Any, Callable

from mendicant.sandbox.policy import MAX_STREAM_BYTES
from mendicant.tools.executors import ExecutorResult

_BINARY_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")


def _workspace_cwd(cwd: Any) -> str:
    if cwd is None:
        return "/workspace"
    raw = str(cwd)
    if raw == "/workspace" or raw.startswith("/workspace/"):
        return raw
    # Host workspace paths (e.g. /data/workspaces/<task>) map to /workspace in the sandbox.
    return "/workspace"


class TaskSandboxExecutor:
    """ExecutorBackend implementation bound to one task_id via sandbox-manager."""

    def __init__(
        self,
        client: Any,
        task_id: str,
        *,
        instance_id: str | None = None,
        disk_free_check: Callable[[], bool] | None = None,
    ) -> None:
        self.client = client
        self.task_id = str(task_id)
        self.instance_id = instance_id
        self.disk_free_check = disk_free_check

    async def _watch_cancel(self, cancel_event: asyncio.Event, exec_request_id: str) -> None:
        await cancel_event.wait()
        try:
            await self.client.cancel_exec(self.task_id, exec_request_id)
        except Exception:
            pass

    async def run_argv(
        self,
        argv: list[str],
        *,
        cwd: Path | str | None = None,
        env: dict | None = None,
        timeout_s: float = 120.0,
        max_output_bytes: int = 4 * 1024 * 1024,
        shell: bool = False,
        cancel_event: asyncio.Event | None = None,
    ) -> ExecutorResult:
        argv_list = [str(a) for a in argv]
        if cancel_event is not None and cancel_event.is_set():
            return ExecutorResult(
                argv=argv_list,
                exit_code=None,
                stdout=b"",
                stderr=b"Execution cancelled before start",
                duration_ms=0.0,
                cancelled=True,
            )
        if self.disk_free_check is not None and not self.disk_free_check():
            return ExecutorResult(
                argv=argv_list,
                exit_code=None,
                stdout=b"",
                stderr=b"degraded_storage: data volume free space below 2 GiB; refusing new tool runs",
                duration_ms=0.0,
            )
        exec_request_id = uuid.uuid4().hex
        cap = max(4096, min(int(max_output_bytes or MAX_STREAM_BYTES), MAX_STREAM_BYTES))
        watch_task: asyncio.Task | None = None
        if cancel_event is not None:
            watch_task = asyncio.create_task(self._watch_cancel(cancel_event, exec_request_id))
        try:
            res = await self.client.exec_argv(
                self.task_id,
                argv_list,
                cwd=_workspace_cwd(cwd),
                env={str(k): str(v) for k, v in (env or {}).items()},
                timeout_s=float(timeout_s),
                max_output_bytes=cap,
                instance_id=self.instance_id,
                exec_request_id=exec_request_id,
            )
        finally:
            if watch_task is not None:
                watch_task.cancel()

        out_raw = res.get("stdout") or ""
        err_raw = res.get("stderr") or ""
        out_b = out_raw.encode("utf-8", errors="replace") if isinstance(out_raw, str) else bytes(out_raw)
        err_b = err_raw.encode("utf-8", errors="replace") if isinstance(err_raw, str) else bytes(err_raw)
        cancelled = bool(res.get("cancelled")) or (cancel_event is not None and cancel_event.is_set() and bool(res.get("timed_out")))
        return ExecutorResult(
            argv=argv_list,
            exit_code=res.get("exit_code"),
            stdout=out_b,
            stderr=err_b,
            duration_ms=float(res.get("duration_ms") or 0.0),
            timed_out=bool(res.get("timed_out")) and not cancelled,
            truncated=bool(res.get("truncated")),
            cancelled=cancelled,
        )

    async def which(self, binary: str) -> bool:
        if not isinstance(binary, str) or not _BINARY_RE.fullmatch(binary):
            return False
        res = await self.run_argv(
            ["/bin/sh", "-c", 'command -v "$1" >/dev/null 2>&1', "mendicant-which", binary],
            timeout_s=10.0,
        )
        return res.exit_code == 0
