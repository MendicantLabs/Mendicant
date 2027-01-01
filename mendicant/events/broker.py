"""In-process post-commit wakeup broker (loop-agnostic and thread-safe)."""

from __future__ import annotations

import asyncio
import threading


class EventBroker:
    """Broadcasts commit notifications without missing events.

    Callers always re-read ``activity_events`` by monotonic ``id > last_id``
    after every wakeup (or fallback timeout), so ``notify`` only needs to wake
    currently waiting loops promptly.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._waiters: set[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = set()
        self._generation = 0

    @property
    def generation(self) -> int:
        with self._lock:
            return self._generation

    def notify(self) -> None:
        with self._lock:
            self._generation += 1
            waiters = list(self._waiters)
        for loop, ev in waiters:
            try:
                loop.call_soon_threadsafe(ev.set)
            except RuntimeError:
                # Event loop closed during shutdown; discard stale waiter.
                with self._lock:
                    self._waiters.discard((loop, ev))

    async def wait_for_change(self, timeout: float = 2.0) -> bool:
        """Wait for ``notify`` or timeout seconds; True means notified."""
        loop = asyncio.get_running_loop()
        ev = asyncio.Event()
        entry = (loop, ev)
        with self._lock:
            self._waiters.add(entry)
        try:
            await asyncio.wait_for(ev.wait(), timeout=timeout)
            return True
        except asyncio.TimeoutError:
            return False
        finally:
            with self._lock:
                self._waiters.discard(entry)


_broker: EventBroker | None = None
_broker_lock = threading.Lock()


def get_broker() -> EventBroker:
    global _broker
    if _broker is None:
        with _broker_lock:
            if _broker is None:
                _broker = EventBroker()
    return _broker
