"""Single-process and single-writer lifecycle guards for SQLite serving."""

from __future__ import annotations

import fcntl
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Self


class SingleProcessError(RuntimeError):
    """Raised when server configuration violates single-process constraints."""


class LockHeldError(SingleProcessError):
    """Raised when another process holds the exclusive database lock."""


def check_single_process_env(env: Mapping[str, str] | None = None) -> None:
    """Reject multi-worker environment settings.

    Mendicant uses direct SQLite WAL writes and mandates exactly one backend
    process. Both ``WEB_CONCURRENCY`` and ``UVICORN_WORKERS`` must be unset or
    exactly ``"1"`` when present.
    """
    environ = os.environ if env is None else env
    for name in ("WEB_CONCURRENCY", "UVICORN_WORKERS"):
        value = environ.get(name)
        if value is not None and value != "1":
            raise SingleProcessError(
                f"{name}={value!r} is not supported: Mendicant runs with exactly one "
                "process (unset the variable or set it to '1')."
            )


class DatabaseLock:
    """Exclusive non-blocking flock on ``<db_dir>/.mendicant.lock``.

    The lock file is created with mode 0600 and kept open for the lifetime of
    the context. The lock file itself is intentionally left in place on release
    so a future opener cannot race on an unlinked inode.
    """

    def __init__(self, directory: str | os.PathLike[str]) -> None:
        self.directory = Path(directory)
        self.path = self.directory / ".mendicant.lock"
        self._fd: int | None = None

    def acquire(self) -> DatabaseLock:
        if self._fd is not None:
            return self
        self.directory.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            os.fchmod(fd, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise LockHeldError(
                    f"database lock {self.path} is already held by another "
                    "Mendicant process; refusing to start a second writer"
                ) from exc
            os.ftruncate(fd, 0)
            os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, str(os.getpid()).encode("ascii"))
        except Exception:
            os.close(fd)
            raise
        self._fd = fd
        return self

    def release(self) -> None:
        fd, self._fd = self._fd, None
        if fd is None:
            return
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def __enter__(self) -> Self:
        return self.acquire()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()
