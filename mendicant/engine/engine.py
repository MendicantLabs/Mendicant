"""TaskEngine: per-task planner loop, worker pool, lifecycle signals, and completion."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
from datetime import datetime, timezone
from typing import Any, Callable

from sqlalchemy import update

from mendicant.agents.scope import EngagementScope
from mendicant.api.deps import write_audit
from mendicant.db.models import Engagement, Intent, WorkerRuntime
from mendicant.db.tx import run_write_tx
from mendicant.engine.decomposer import GoalDecomposer
from mendicant.engine.planner import Planner
from mendicant.engine.policy_center import PolicyCenter
from mendicant.engine.worker import Worker
from mendicant.events.outbox import record_event
from mendicant.llm.types import UsageLimitExceeded
from mendicant.security.redaction import redact_text
from mendicant.tools.approvals import get_approval_service
from mendicant.tools.gate import ToolGate
from mendicant.tools.policy_gate import PolicyGate

logger = logging.getLogger(__name__)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class TaskEngine:
    """Owns planner task, worker tasks, policy center, and domain wake counters for one task."""

    def __init__(
        self,
        engagement_id: str,
        *,
        session_factory: Any,
        pool: Any,
        tool_runtime: Any,
        tool_gate: Any = None,
        approval_service: Any = None,
        policy_gate: Any = None,
        mcp_manager: Any = None,
        concurrency: int = 3,
        data_dir: Any = None,
        config: dict | None = None,
        mode: str = "guided",
        scope: EngagementScope | None = None,
        policy_revision: int = 1,
        policy_center: PolicyCenter | None = None,
        manager_ref: Any = None,
    ) -> None:
        self.engagement_id = str(engagement_id)
        self.session_factory = session_factory
        self.pool = pool
        self.tool_runtime = tool_runtime
        self.runtime = tool_runtime
        self.mcp_manager = mcp_manager
        self.data_dir = data_dir
        self.config: dict[str, Any] = dict(config or {})
        self.mode = mode or "guided"
        self.manager_ref = manager_ref

        self.policy_gate = policy_gate if policy_gate is not None else PolicyGate(session_factory)
        self.approval_service = approval_service if approval_service is not None else get_approval_service(session_factory)
        self.tool_gate = tool_gate if tool_gate is not None else ToolGate(
            session_factory,
            runtime=tool_runtime,
            policy_gate=self.policy_gate,
            approval_service=self.approval_service,
        )

        if policy_center is not None:
            self.policy_center = policy_center
        else:
            self.policy_center = PolicyCenter(
                scope if scope is not None else EngagementScope(),
                revision=int(policy_revision or 1),
                mode=self.mode,
                always_ask_categories=list(self.config.get("always_ask_categories") or []),
                block_unreviewed_skills=bool(self.config.get("block_unreviewed_skills", False)),
            )
        self.scope = self.policy_center.scope

        conc = int(concurrency or 4)
        self.concurrency = max(1, min(16, conc))
        self.concurrency_target = self.concurrency

        self.stop_event = asyncio.Event()
        self.pausing_event = asyncio.Event()
        self.run_cancel_event = asyncio.Event()
        self._wake_event = asyncio.Event()

        self.graph_change_seq: int = 0
        self._last_wake_seq: int = -1
        self._last_wake_reason: str = "graph_change"

        self.work_cond: asyncio.Condition = asyncio.Condition()
        self.work_seq: int = 0

        self.active_intent_ids: set[str] = set()
        self._active_intent_ids = self.active_intent_ids
        self.worker_states: dict[str, dict[str, Any]] = {}

        self.worker_tasks: list[asyncio.Task] = []
        self.planner_task: asyncio.Task | None = None
        self.worker_stop_events: dict[str, asyncio.Event] = {}
        self.worker_extra_stops = self.worker_stop_events
        self._workers: dict[str, asyncio.Task] = {}
        self._worker_counter = 0

        self.decomposer = GoalDecomposer(pool, session_factory)
        self.planner = Planner(pool, session_factory, on_intents_enqueued=self._on_intents_enqueued)
        self.turn_runner_factory: Any = None

        self._loop: asyncio.AbstractEventLoop | None = None
        self._loop_thread_id: int | None = None
        self._bg_tasks: set[asyncio.Task] = set()
        self._stop_lock = asyncio.Lock()
        self._complete_lock = asyncio.Lock()
        self._budget_lock = asyncio.Lock()
        self._budget_event_emitted = False
        self._started = False

    @property
    def emergency_stop(self) -> bool:
        return bool(self.policy_center.emergency_stop)

    @emergency_stop.setter
    def emergency_stop(self, value: bool) -> None:
        if value:
            self.policy_center.set_emergency_stop()
        else:
            self.policy_center.clear_emergency_stop()

    @property
    def engine_paused(self) -> bool:
        return self.pausing_event.is_set()

    @property
    def _worker_tasks(self) -> list[asyncio.Task]:
        return self.worker_tasks

    @property
    def _planner_task(self) -> asyncio.Task | None:
        return self.planner_task

    @_planner_task.setter
    def _planner_task(self, value: asyncio.Task | None) -> None:
        self.planner_task = value

    @property
    def _tasks(self) -> list[asyncio.Task]:
        out: list[asyncio.Task] = []
        if self.planner_task is not None:
            out.append(self.planner_task)
        out.extend(self.worker_tasks)
        return [t for t in out if not t.done()]

    @property
    def worker_ids(self) -> list[str]:
        return [wid for wid, t in self._workers.items() if not t.done()]

    @property
    def active_intent_count(self) -> int:
        return len(self.active_intent_ids)

    def _run_on_loop_thread(self, fn: Callable[[], None]) -> None:
        try:
            running = asyncio.get_running_loop()
            self._loop = running
            self._loop_thread_id = threading.get_ident()
            fn()
            return
        except RuntimeError:
            pass
        loop = self._loop
        if loop is not None and not loop.is_closed():
            if self._loop_thread_id is None or threading.get_ident() == self._loop_thread_id:
                fn()
            else:
                try:
                    loop.call_soon_threadsafe(fn)
                except RuntimeError:
                    pass

    def _track_bg_task(self, coro: Any) -> asyncio.Task | None:
        try:
            loop = self._loop or asyncio.get_running_loop()
        except RuntimeError:
            coro.close()
            return None
        task = loop.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    def _on_intents_enqueued(self) -> None:
        """Planner post-commit intent enqueue callback: wakes workers, never self-graph-wake."""
        self._run_on_loop_thread(lambda: self._track_bg_task(self.notify_workers()))

    def notify_graph_change(self) -> None:
        """Synchronous post-commit domain graph change hook (never called on rollback)."""
        def _do() -> None:
            self.graph_change_seq += 1
            self._last_wake_reason = "graph_change"
            self._wake_event.set()

        self._run_on_loop_thread(_do)

    def wake_from_external(self, reason: str = "graph_change") -> None:
        """External operator/router wake: bump graph seq, wake planner and workers."""
        def _do() -> None:
            self.graph_change_seq += 1
            self._last_wake_reason = "operator" if reason == "operator" else "graph_change"
            self._wake_event.set()
            self._track_bg_task(self.notify_workers())

        self._run_on_loop_thread(_do)

    async def notify_workers(self) -> None:
        async with self.work_cond:
            self.work_seq += 1
            self.work_cond.notify_all()

    def set_pausing(self) -> None:
        self.pausing_event.set()

    def _on_worker_done(self, wid: str, task: asyncio.Task) -> None:
        if self._workers.get(wid) is task:
            self._workers.pop(wid, None)
        if task in self.worker_tasks:
            with contextlib.suppress(ValueError):
                self.worker_tasks.remove(task)
        if not task.cancelled():
            with contextlib.suppress(Exception):
                exc = task.exception()
                if exc is not None:
                    logger.error("worker task %s exited unexpectedly: %s", wid, redact_text(str(exc))[:300])

    def spawn_worker(self) -> str:
        """Spawn one new Worker task with a fresh monotonic worker_id."""
        self._loop = asyncio.get_running_loop()
        self._loop_thread_id = threading.get_ident()
        self._worker_counter += 1
        wid = f"w-{self._worker_counter}"
        self.worker_stop_events[wid] = asyncio.Event()
        worker = Worker(self, wid)
        task = self._loop.create_task(worker.run(), name=f"worker-{self.engagement_id[:8]}-{wid}")
        self._workers[wid] = task
        self.worker_tasks.append(task)
        task.add_done_callback(lambda t, wid=wid: self._on_worker_done(wid, t))
        return wid

    async def start(self) -> None:
        """Start planner and worker loops idempotently (no duplicate loops on repeat call)."""
        self._loop = asyncio.get_running_loop()
        self._loop_thread_id = threading.get_ident()
        if self.planner_task is not None and not self.planner_task.done():
            self._wake_event.set()
            return

        self.stop_event.clear()
        self.run_cancel_event = asyncio.Event()
        self.worker_tasks = [t for t in self.worker_tasks if not t.done()]
        for _ in range(max(1, int(self.concurrency))):
            self.spawn_worker()

        self._last_wake_seq = -1
        self._last_wake_reason = "graph_change"
        self.planner_task = asyncio.create_task(
            self._planner_loop(), name=f"planner-{self.engagement_id[:8]}"
        )
        self._started = True
        self._wake_event.set()

    async def _planner_loop(self) -> None:
        debounce_s = max(0.05, min(10.0, float(self.config.get("planner_debounce_s", 2.0) or 2.0)))
        fallback_tick_s = max(1.0, min(600.0, float(self.config.get("planner_fallback_tick_s", 30.0) or 30.0)))

        while not self.stop_event.is_set():
            if self.pausing_event.is_set() or self.policy_center.emergency_stop:
                # Idle while paused without consuming _wake_event so resume wakes are never lost.
                try:
                    await asyncio.wait_for(self.stop_event.wait(), timeout=0.15)
                except asyncio.TimeoutError:
                    pass
                continue

            try:
                await asyncio.wait_for(self._wake_event.wait(), timeout=fallback_tick_s)
                reason = self._last_wake_reason or "graph_change"
            except asyncio.TimeoutError:
                reason = "fallback_tick"

            self._wake_event.clear()
            if self.stop_event.is_set():
                break

            # Coalesce burst of graph changes within debounce window.
            try:
                stopped = await asyncio.wait_for(self.stop_event.wait(), timeout=debounce_s)
                if stopped:
                    break
            except asyncio.TimeoutError:
                pass

            if self.stop_event.is_set():
                break

            if self.pausing_event.is_set() or self.policy_center.emergency_stop:
                # Preserve pending _wake_event so the first non-paused iteration consumes it.
                continue

            # All domain changes up to now are reflected in context we are about to build.
            self._wake_event.clear()
            seq_before = self.graph_change_seq
            force_llm = self._last_wake_seq == -1 or reason == "operator"
            try:
                res = await self.planner.wake(
                    self.engagement_id,
                    reason=reason,
                    policy_center=self.policy_center,
                    graph_change_seq=seq_before,
                    last_wake_graph_change_seq=self._last_wake_seq,
                    force_llm=force_llm,
                    task_config=self.config,
                    cancel_event=self.run_cancel_event,
                )
                self._last_wake_seq = seq_before
            except asyncio.CancelledError:
                raise
            except UsageLimitExceeded:
                self._last_wake_seq = seq_before
                await self.handle_budget_exhausted()
                continue
            except Exception as exc:
                self._last_wake_seq = seq_before
                if self.stop_event.is_set():
                    break
                logger.exception("planner wake failed for %s", self.engagement_id)
                err_short = redact_text(str(exc))[:250] or type(exc).__name__

                async def _err_tx(session) -> None:
                    await record_event(
                        session,
                        "planner.wake",
                        engagement_id=self.engagement_id,
                        payload={
                            "wake_reason": reason,
                            "emitted_intents": 0,
                            "rejected_intents": 0,
                            "llm_called": False,
                            "error": err_short,
                        },
                    )

                with contextlib.suppress(Exception):
                    await run_write_tx(self.session_factory, _err_tx)
                continue

            if (
                isinstance(res, dict)
                and res.get("all_root_goals_proven")
                and not self.stop_event.is_set()
                and not self.pausing_event.is_set()
                and not self.config.get("disable_auto_complete", False)
            ):
                await self.complete(reason="goals_proven")
                break

    async def handle_budget_exhausted(self) -> dict[str, Any]:
        """Ensure DB task is paused/budget_exhausted and emit exactly one status_changed event."""
        self.pausing_event.set()

        async with self._budget_lock:
            return await self._handle_budget_exhausted_locked()

    async def _handle_budget_exhausted_locked(self) -> dict[str, Any]:
        async def _tx(session) -> dict[str, Any]:
            row = await session.get(Engagement, self.engagement_id)
            if row is None:
                return {}
            from_status = row.status
            already = row.status == "paused" and row.status_reason == "budget_exhausted"
            if not already:
                row.status = "paused"
                row.status_reason = "budget_exhausted"
                row.state_version = int(row.state_version or 0) + 1
                row.updated_at = _utcnow()
                await session.flush()
            new_sv = int(row.state_version or 0)
            should_emit = (not already) or (not self._budget_event_emitted)
            if should_emit:
                await record_event(
                    session,
                    "task.status_changed",
                    engagement_id=self.engagement_id,
                    payload={
                        "task_id": self.engagement_id,
                        "from_status": from_status if from_status != "paused" else "running",
                        "to_status": "paused",
                        "status_reason": "budget_exhausted",
                        "state_version": new_sv,
                    },
                )
            return {
                "status": row.status,
                "status_reason": row.status_reason,
                "state_version": new_sv,
                "emitted": should_emit,
            }

        res = await run_write_tx(self.session_factory, _tx)
        if res.get("emitted"):
            self._budget_event_emitted = True
        return res

    async def mark_budget_exhausted(self) -> dict[str, Any]:
        return await self.handle_budget_exhausted()

    async def complete(self, reason: str = "goals_proven") -> dict[str, Any]:
        """Commit completed status + task.completed event atomically, then stop loops."""
        async with self._complete_lock:
            now = _utcnow()

            async def _tx(session) -> dict[str, Any]:
                row = await session.get(Engagement, self.engagement_id)
                if row is None:
                    return {}
                from_status = row.status
                if row.status == "completed" and self.stop_event.is_set():
                    return {
                        "id": row.id,
                        "status": row.status,
                        "status_reason": row.status_reason,
                        "state_version": int(row.state_version or 0),
                        "already_completed": True,
                    }
                row.status = "completed"
                row.status_reason = reason
                row.closed_at = now
                row.state_version = int(row.state_version or 0) + 1
                row.updated_at = now
                new_sv = int(row.state_version or 0)
                await session.flush()

                await record_event(
                    session,
                    "task.status_changed",
                    engagement_id=self.engagement_id,
                    payload={
                        "task_id": self.engagement_id,
                        "from_status": from_status,
                        "to_status": "completed",
                        "status_reason": reason,
                        "state_version": new_sv,
                    },
                )
                await record_event(
                    session,
                    "task.completed",
                    engagement_id=self.engagement_id,
                    payload={
                        "task_id": self.engagement_id,
                        "id": self.engagement_id,
                        "status": "completed",
                        "status_reason": reason,
                        "reason": reason,
                        "state_version": new_sv,
                    },
                )
                rows = list(
                    (
                        await session.execute(
                            update(Intent)
                            .where(Intent.engagement_id == self.engagement_id, Intent.status == "running")
                            .values(
                                status="interrupted",
                                error=reason[:300],
                                finished_at=now,
                                heartbeat_at=now,
                                lease_expires_at=None,
                                state_version=Intent.state_version + 1,
                            )
                            .returning(Intent.id, Intent.attempts)
                        )
                    ).all()
                )
                for iid, attempts in rows:
                    await record_event(
                        session,
                        "intent.interrupted",
                        engagement_id=self.engagement_id,
                        payload={
                            "intent_id": iid,
                            "status": "interrupted",
                            "error": reason[:200],
                            "attempts": int(attempts or 0),
                        },
                    )
                await write_audit(
                    session,
                    action="task.complete",
                    actor="operator" if reason != "goals_proven" else "planner",
                    target_type="engagement",
                    target_id=self.engagement_id,
                    diff={"status_reason": reason, "state_version": new_sv},
                )
                return {
                    "id": row.id,
                    "task_id": row.id,
                    "status": "completed",
                    "status_reason": reason,
                    "state_version": new_sv,
                    "policy_revision": int(row.policy_revision or 1),
                    "policy_stopped": bool(row.policy_stopped),
                }

            summary = await run_write_tx(self.session_factory, _tx)
            if not summary:
                return summary

            # Post-commit cooperative loop stop (no task cancels itself mid-frame).
            self.stop_event.set()
            self.run_cancel_event.set()
            self.pausing_event.set()
            self._wake_event.set()
            self._track_bg_task(self.notify_workers())
            with contextlib.suppress(Exception):
                await self.approval_service.reject_pending_for_engagement(self.engagement_id, reason=reason)
            return summary

    async def stop(
        self,
        *,
        mark_intents_interrupted: bool = True,
        reason: str = "operator_stop",
    ) -> None:
        """Stop loops cleanly; running intents become interrupted and never requeued."""
        self.stop_event.set()
        self.run_cancel_event.set()
        self.pausing_event.set()
        self._wake_event.set()

        async with self._stop_lock:
            with contextlib.suppress(Exception):
                async with self.work_cond:
                    self.work_cond.notify_all()

            current = asyncio.current_task()
            tasks = [
                t
                for t in ([self.planner_task] + list(self.worker_tasks))
                if t is not None and not t.done() and t is not current
            ]
            for t in tasks:
                t.cancel()
            if tasks:
                done, pending = await asyncio.wait(tasks, timeout=5.0)
                for t in pending:
                    t.cancel()
                if pending:
                    with contextlib.suppress(Exception):
                        await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), timeout=3.0)
                for t in done:
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        t.exception()

            now = _utcnow()

            if mark_intents_interrupted:
                async def _int_tx(session) -> None:
                    rows = list(
                        (
                            await session.execute(
                                update(Intent)
                                .where(Intent.engagement_id == self.engagement_id, Intent.status == "running")
                                .values(
                                    status="interrupted",
                                    error=reason[:500],
                                    finished_at=now,
                                    heartbeat_at=now,
                                    lease_expires_at=None,
                                    state_version=Intent.state_version + 1,
                                )
                                .returning(Intent.id, Intent.attempts)
                            )
                        ).all()
                    )
                    for iid, attempts in rows:
                        await record_event(
                            session,
                            "intent.interrupted",
                            engagement_id=self.engagement_id,
                            payload={
                                "intent_id": iid,
                                "status": "interrupted",
                                "error": reason[:300],
                                "attempts": int(attempts or 0),
                            },
                        )

                with contextlib.suppress(Exception):
                    await run_write_tx(self.session_factory, _int_tx)

            async def _wr_tx(session) -> None:
                await session.execute(
                    update(WorkerRuntime)
                    .where(WorkerRuntime.engagement_id == self.engagement_id)
                    .values(status="stopped", current_intent_id=None, updated_at=now, last_heartbeat_at=now)
                )

            with contextlib.suppress(Exception):
                await run_write_tx(self.session_factory, _wr_tx)

            for st in self.worker_states.values():
                st["status"] = "stopped"
                st["current_intent_id"] = None
            self.worker_tasks.clear()
            self._workers.clear()
            self.planner_task = None
            self._started = False

    def emergency_halt(self, reason: str = "emergency_stop", *, actor: str = "operator") -> list[asyncio.Task]:
        """Synchronous immediate halt: sets policy/stop flags and cancels loop tasks now."""
        self.policy_center.set_emergency_stop(actor=actor)
        self.stop_event.set()
        self.run_cancel_event.set()
        self.pausing_event.set()
        self._wake_event.set()
        cancelled: list[asyncio.Task] = []
        for t in [self.planner_task] + list(self.worker_tasks):
            if t is not None and not t.done():
                t.cancel()
                cancelled.append(t)
        return cancelled


__all__ = ["TaskEngine"]
