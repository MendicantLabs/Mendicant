"""Short-transaction helpers for SQLite direct WAL (PRD 6.5).

Rule: never await LLM calls, tool/network calls, approval waits, or sleeps
inside a session transaction. ``run_write_tx`` runs a short unit of work,
commits immediately, rolls back cleanly on lock/busy errors, and retries with
bounded exponential backoff plus jitter outside the transaction.

Post-commit callbacks registered via ``enqueue_post_commit(session, cb)`` run
only after an outer transaction commits and are discarded on rollback.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import random
import time
from collections import deque
from typing import Any, Awaitable, Callable, TypeVar

from sqlalchemy import event
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger("mendicant.db.tx")

TX_WARN_SECONDS = 2.0
DEFAULT_RETRIES = 8

_T = TypeVar("_T")
_Callback = Callable[[], Any]

_lock_retries_total = 0
_long_tx_total = 0
_tx_durations_ms: deque[float] = deque(maxlen=512)
_POST_COMMIT_KEY = "_mendicant_post_commit_callbacks"
_LISTENERS_KEY = "_mendicant_post_commit_listeners"


def _is_lock_error(exc: OperationalError) -> bool:
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


def _invoke_callback(cb: _Callback) -> None:
    try:
        result = cb()
        if inspect.isawaitable(result):
            loop = asyncio.get_running_loop()
            loop.create_task(result)  # type: ignore[arg-type]
    except Exception:  # noqa: BLE001 - callback must never break commit result
        logger.exception("post-commit callback failed")


def _after_commit(session: Any) -> None:
    callbacks = list(session.info.pop(_POST_COMMIT_KEY, []))
    for cb in callbacks:
        _invoke_callback(cb)


def _after_rollback(session: Any) -> None:
    session.info.pop(_POST_COMMIT_KEY, None)


def enqueue_post_commit(session: AsyncSession, callback: _Callback) -> None:
    """Register a sync (or coroutine-returning) callback after outer commit."""
    sync_session = session.sync_session
    callbacks = sync_session.info.setdefault(_POST_COMMIT_KEY, [])
    callbacks.append(callback)
    if not sync_session.info.get(_LISTENERS_KEY):
        event.listen(sync_session, "after_commit", _after_commit)
        event.listen(sync_session, "after_rollback", _after_rollback)
        sync_session.info[_LISTENERS_KEY] = True


def _record_duration(start: float, correlation_id: str | None) -> None:
    global _long_tx_total
    elapsed_ms = (time.monotonic() - start) * 1000.0
    _tx_durations_ms.append(elapsed_ms)
    if elapsed_ms / 1000.0 > TX_WARN_SECONDS:
        _long_tx_total += 1
        logger.warning(
            "long_transaction duration_ms=%.1f correlation_id=%s",
            elapsed_ms,
            correlation_id,
        )


def tx_stats() -> dict[str, Any]:
    samples = sorted(_tx_durations_ms)
    p50 = samples[len(samples) // 2] if samples else 0.0
    p95 = samples[min(len(samples) - 1, int(len(samples) * 0.95))] if samples else 0.0
    return {
        "write_tx_samples": len(samples),
        "p50_ms": round(p50, 3),
        "p95_ms": round(p95, 3),
        "long_transactions": _long_tx_total,
        "lock_retries": _lock_retries_total,
    }


async def run_write_tx(
    session_factory: Any,
    fn: Callable[[AsyncSession], Awaitable[_T]],
    *,
    retries: int = DEFAULT_RETRIES,
    correlation_id: str | None = None,
) -> _T:
    """Execute ``fn(session)`` in a short committed transaction with retries."""
    global _lock_retries_total
    max_attempts = max(1, retries)
    last_exc: OperationalError | None = None
    for attempt in range(max_attempts):
        session = session_factory()
        start = time.monotonic()
        try:
            async with session.begin():
                result = await fn(session)
            _record_duration(start, correlation_id)
            return result
        except OperationalError as exc:
            await session.rollback()
            last_exc = exc
            if not _is_lock_error(exc) or attempt >= max_attempts - 1:
                raise
            _lock_retries_total += 1
            delay = min(0.8, 0.05 * (2**attempt)) + random.uniform(0.0, 0.03)
            await asyncio.sleep(delay)
        except BaseException:
            if session.in_transaction():
                await session.rollback()
            raise
        finally:
            await session.close()
    assert last_exc is not None
    raise last_exc


async def run_read_tx(
    session_factory: Any,
    fn: Callable[[AsyncSession], Awaitable[_T]],
    *,
    retries: int = 4,
) -> _T:
    """Run a short read query in a session that is closed before returning."""
    last_exc: OperationalError | None = None
    for attempt in range(max(1, retries)):
        session = session_factory()
        try:
            result = await fn(session)
            await session.commit()
            return result
        except OperationalError as exc:
            await session.rollback()
            last_exc = exc
            if not _is_lock_error(exc) or attempt >= retries - 1:
                raise
            await asyncio.sleep(min(0.4, 0.05 * (2**attempt)))
        finally:
            await session.close()
    assert last_exc is not None
    raise last_exc




