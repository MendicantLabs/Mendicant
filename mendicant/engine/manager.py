"""TaskManager: singleton lifecycle manager for TaskEngine instances."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from mendicant.agents.scope import EngagementScope
from mendicant.api.deps import write_audit
from mendicant.api.errors import APIError
from mendicant.db.models import AppSetting, Engagement, Intent, WorkerRuntime
from mendicant.db.tx import run_read_tx, run_write_tx
from mendicant.engine.claim import recover_running_intents
from mendicant.engine.engine import TaskEngine
from mendicant.engine.scope_ops import apply_task_scope_change, validate_scope_payload
from mendicant.events.outbox import record_event
from mendicant.llm.pool import LLMProfilePool
from mendicant.llm.types import UsageLimitExceeded
from mendicant.security.redaction import redact_text
from mendicant.tools.approvals import get_approval_service
from mendicant.tools.gate import ToolGate
from mendicant.tools.policy_gate import PolicyGate
from mendicant.tools.runtime import RealToolRuntime

logger = logging.getLogger(__name__)

RESUMABLE_STATUSES = ("paused", "stopped", "interrupted", "failed", "completed")
#: Statuses that count as an active or still-draining assessment for single-active admission.
ACTIVE_ADMISSION_STATUSES = ("starting", "running", "pausing", "stopping")
EFFECTIVE_MAX_RUNNING_TASKS = 1


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class TaskManager:
    """Coordinates start/pause/resume/stop/emergency-stop, scaling, and global caps."""

    def __init__(
        self,
        session_factory: Any,
        *,
        pool: Any = None,
        tool_runtime: Any = None,
        tool_gate: Any = None,
        mcp_manager: Any = None,
        data_dir: Any = None,
        dev_local_executor: bool = False,
        sandbox_orchestrator: Any | None = None,
        max_running_tasks: int = 5,
        global_worker_cap: int = 24,
    ) -> None:
        self.session_factory = session_factory
        self.pool = pool
        self._owns_pool = pool is None
        self.mcp_manager = mcp_manager
        self.data_dir = Path(data_dir) if data_dir is not None else None
        self.dev_local_executor = bool(dev_local_executor)
        self.sandbox_orchestrator = sandbox_orchestrator
        self.max_running_tasks = int(max_running_tasks)
        self.global_worker_cap = int(global_worker_cap)

        self.tool_runtime = tool_runtime if tool_runtime is not None else RealToolRuntime(
            session_factory,
            allow_local_executor=self.dev_local_executor,
            mcp_manager=mcp_manager,
        )
        self.runtime = self.tool_runtime
        if sandbox_orchestrator is not None and getattr(self.tool_runtime, "sandbox_router", None) is None:
            self.tool_runtime.sandbox_router = sandbox_orchestrator
        self.approval_service = get_approval_service(session_factory)
        self.policy_gate = PolicyGate(session_factory)
        self.tool_gate = tool_gate if tool_gate is not None else ToolGate(
            session_factory,
            runtime=self.tool_runtime,
            policy_gate=self.policy_gate,
            approval_service=self.approval_service,
        )

        self.engines: dict[str, TaskEngine] = {}
        self._lock = asyncio.Lock()
        self.emergency_flags: dict[str, bool] = {}
        self._global_emergency_stop = False
        self._closed = False

    async def _ensure_pool(self) -> Any:
        if self.pool is None:
            self.pool = LLMProfilePool(self.session_factory)
            self._owns_pool = True
        return self.pool

    @staticmethod
    def _summary_row(row: Engagement) -> dict[str, Any]:
        return {
            "id": row.id,
            "task_id": row.id,
            "status": row.status,
            "status_reason": row.status_reason,
            "state_version": int(row.state_version or 0),
            "policy_revision": int(row.policy_revision or 1),
            "policy_stopped": bool(row.policy_stopped),
            "mode": row.mode,
            "concurrency": int(row.concurrency or 4),
        }

    async def _summary(self, task_id: str) -> dict[str, Any]:
        async def _q(session) -> dict[str, Any]:
            row = await session.get(Engagement, task_id)
            if row is None:
                raise APIError(404, "task_not_found", "Task not found")
            return self._summary_row(row)

        return await run_read_tx(self.session_factory, _q)

    async def _load_row(self, task_id: str) -> Engagement:
        async def _q(session) -> Engagement:
            row = await session.get(Engagement, task_id)
            if row is None:
                raise APIError(404, "task_not_found", "Task not found")
            _ = (
                row.id,
                row.name,
                row.objective,
                row.rules_of_engagement,
                row.status,
                row.status_reason,
                row.state_version,
                row.policy_revision,
                row.policy_stopped,
                row.mode,
                row.concurrency,
                row.scope_json,
                row.config_json,
            )
            return row

        return await run_read_tx(self.session_factory, _q)

    @staticmethod
    def _check_expected(row: Engagement, expected_state_version: int | None) -> None:
        if row.archived_at is not None:
            raise APIError(
                409,
                "task_read_only",
                "Archived assessment lifecycle records are read-only.",
            )
        if expected_state_version is not None and int(row.state_version or 0) != int(expected_state_version):
            sv = int(row.state_version or 0)
            raise APIError(
                409,
                "state_version_conflict",
                "Task state changed since request was prepared",
                {
                    "current_state_version": sv,
                    "state_version": sv,
                    "current_status": row.status,
                },
            )

    def _engine_live(self, task_id: str) -> bool:
        eng = self.engines.get(task_id)
        if eng is None or eng.stop_event.is_set():
            return False
        return eng.planner_task is not None and not eng.planner_task.done()

    async def _global_stop_active(self) -> bool:
        async def _q(session) -> bool:
            s = await session.get(AppSetting, "global_emergency_stop")
            if s is not None and isinstance(s.value_json, dict):
                return bool(s.value_json.get("v", False))
            return False

        active = await run_read_tx(self.session_factory, _q)
        self._global_emergency_stop = active
        return active

    async def _max_running_limit(self) -> int:
        # max_running_tasks is deprecated for configuration; single-active is enforced in code.
        return EFFECTIVE_MAX_RUNNING_TASKS

    @staticmethod
    def _other_active_stmt(task_id: str):
        return (
            select(Engagement.id, Engagement.name, Engagement.status)
            .where(
                Engagement.status.in_(ACTIVE_ADMISSION_STATUSES),
                Engagement.archived_at.is_(None),
                Engagement.id != task_id,
            )
            .order_by(Engagement.updated_at.desc(), Engagement.id.asc())
            .limit(5)
        )

    async def _assert_single_active_tx(self, session: Any, task_id: str) -> None:
        rows = (await session.execute(self._other_active_stmt(task_id))).all()
        if rows:
            raise APIError(
                409,
                "max_running_tasks_reached",
                f"Another assessment ('{redact_text(str(rows[0][1] or ''))[:120]}', status {rows[0][2]}) is currently active or draining; pause or stop it safely before starting or resuming this one",
                {
                    "max_running_tasks": EFFECTIVE_MAX_RUNNING_TASKS,
                    "active_assessments": [
                        {"id": r[0], "engagement_id": r[0], "name": r[1], "status": r[2]}
                        for r in rows
                    ],
                    "active_task_id": rows[0][0],
                    "active_task_status": rows[0][2],
                },
            )

    async def _assert_single_active(self, task_id: str) -> None:
        await run_read_tx(self.session_factory, lambda s: self._assert_single_active_tx(s, task_id))

    async def _active_engine_workers_except(self, exclude_task_id: str) -> int:
        engine_ids = [
            tid for tid, e in self.engines.items()
            if tid != exclude_task_id and not e.stop_event.is_set()
        ]
        if not engine_ids:
            return 0

        async def _q(session):
            res = await session.execute(
                select(Engagement.id).where(
                    Engagement.id.in_(engine_ids),
                    Engagement.status.in_(ACTIVE_ADMISSION_STATUSES),
                )
            )
            return {r[0] for r in res.all()}

        active_ids = await run_read_tx(self.session_factory, _q)
        return sum(
            int(e.concurrency_target or 0)
            for tid, e in self.engines.items()
            if tid in active_ids and not e.stop_event.is_set()
        )

    async def _emit_status_tx(
        self,
        task_id: str,
        *,
        to_status: str,
        status_reason: str | None,
        expected_state_version: int | None = None,
        extra_values: dict[str, Any] | None = None,
        audit_action: str | None = None,
        actor: str = "operator",
        reject_terminal: bool = False,
    ) -> dict[str, Any]:
        async def _tx(session) -> dict[str, Any]:
            row = await session.get(Engagement, task_id)
            if row is None:
                raise APIError(404, "task_not_found", "Task not found")
            if row.archived_at is not None:
                raise APIError(409, "task_read_only", "Archived assessment lifecycle records are read-only.")
            if to_status == "stopped" and row.status == "stopped":
                return self._summary_row(row)
            if reject_terminal and row.status in {"completed", "stopped", "failed", "archived"}:
                raise APIError(409, "task_read_only", "Historical assessment lifecycle records are read-only.")
            if expected_state_version is not None and int(row.state_version or 0) != int(expected_state_version):
                sv = int(row.state_version or 0)
                raise APIError(
                    409,
                    "state_version_conflict",
                    "Task state changed since request was prepared",
                    {"current_state_version": sv, "state_version": sv, "current_status": row.status},
                )
            from_status = row.status
            row.status = to_status
            row.status_reason = status_reason
            row.state_version = int(row.state_version or 0) + 1
            row.updated_at = _utcnow()
            if extra_values:
                for k, v in extra_values.items():
                    setattr(row, k, v)
            await session.flush()
            await record_event(
                session,
                "task.status_changed",
                engagement_id=task_id,
                actor=actor,
                payload={
                    "task_id": task_id,
                    "from_status": from_status,
                    "to_status": to_status,
                    "status_reason": status_reason,
                    "state_version": int(row.state_version or 0),
                },
            )
            if audit_action:
                await write_audit(
                    session,
                    action=audit_action,
                    actor=actor,
                    target_type="engagement",
                    target_id=task_id,
                    diff={"from_status": from_status, "to_status": to_status, "status_reason": status_reason},
                )
            return self._summary_row(row)

        return await run_write_tx(self.session_factory, _tx)

    async def execution_readiness(
        self,
        task_id: str,
        *,
        provision: bool = False,
        live: bool = False,
    ) -> dict[str, Any]:
        """Inspect the selected executor without creating goals or model calls."""
        return await self.tool_runtime.readiness.inspect(
            task_id,
            provision=provision,
            live=live,
        )

    async def _execution_preflight_or_fail(self, task_id: str) -> dict[str, Any]:
        report = await self.execution_readiness(task_id, provision=True, live=True)
        if not report.get("ready"):
            raise APIError(
                503,
                "execution_environment_not_ready",
                "Selected execution environment is not ready; no goals or model calls were created",
                {"readiness": report},
            )
        return report

    async def _sandbox_provision_or_fail(self, task_id: str) -> Any | None:
        orch = self.sandbox_orchestrator
        if orch is None or not getattr(orch, "enabled", False):
            return None
        try:
            return await orch.ensure_task_sandbox(task_id)
        except Exception as exc:
            async def _fail_tx(session) -> None:
                row = await session.get(Engagement, task_id)
                if row is not None and row.status == "running":
                    row.status = "failed"
                    row.status_reason = "sandbox_provision_failed"
                    row.state_version = int(row.state_version or 0) + 1
                    await record_event(
                        session,
                        "task.status_changed",
                        engagement_id=task_id,
                        payload={
                            "task_id": task_id,
                            "from_status": "running",
                            "to_status": "failed",
                            "status_reason": "sandbox_provision_failed",
                        },
                    )

            with contextlib.suppress(Exception):
                await run_write_tx(self.session_factory, _fail_tx)
            code = getattr(exc, "code", None) or type(exc).__name__
            raise APIError(
                503,
                "sandbox_provision_failed",
                f"Sandbox provisioning failed ({code}); task marked failed and no host tools ran",
            ) from exc

    async def _sandbox_stop_quietly(self, task_id: str) -> None:
        orch = self.sandbox_orchestrator
        if orch is not None and getattr(orch, "enabled", False):
            with contextlib.suppress(Exception):
                await orch.stop_task_sandbox(task_id)

    async def start_task(self, task_id: str, *, expected_state_version: int | None = None) -> dict[str, Any]:
        async with self._lock:
            row = await self._load_row(task_id)
            self._check_expected(row, expected_state_version)

            if row.status == "running" and self._engine_live(task_id):
                # Idempotent Start must not wake workers without a fresh executor check.
                await self._execution_preflight_or_fail(task_id)
                eng = self.engines[task_id]
                eng._wake_event.set()
                return self._summary_row(row)

            # Scope must be valid and non-empty.
            sc = validate_scope_payload(row.scope_json or {})
            if not (sc.allowed_networks or sc.allowed_domains):
                raise APIError(400, "scope_required", "Scope must include at least one allowed network or domain")

            if await self._global_stop_active():
                raise APIError(409, "emergency_stop_active", "Global emergency stop is active", {"scope": "global"})
            if bool(row.policy_stopped) or self.emergency_flags.get(task_id, False):
                raise APIError(
                    409,
                    "emergency_stop_active",
                    "Task is emergency-stopped; explicit resume with clear_emergency_stop=true is required",
                    {"scope": task_id},
                )

            if row.status != "draft":
                raise APIError(
                    409,
                    "invalid_transition",
                    "Only draft tasks can be started; use resume or reopen for existing work",
                    {"current_status": row.status, "allowed_source_status": "draft"},
                )

            # Live execution preflight precedes profile setup, lifecycle CAS,
            # engine construction, goals, and every model call.
            await self._execution_preflight_or_fail(task_id)

            # Verify planner and worker LLM profiles resolve after refreshing pool slots.
            pool = await self._ensure_pool()
            if hasattr(pool, "reload_from_db"):
                await pool.reload_from_db()
            task_cfg = dict(row.config_json or {})
            try:
                await pool.resolve_profile(role="planner", engagement_id=task_id, task_config=task_cfg)
                await pool.resolve_profile(role="worker", engagement_id=task_id, task_config=task_cfg)
            except Exception as exc:
                raise APIError(
                    400,
                    "llm_profile_required",
                    "No enabled LLM profile resolves for planner and worker roles",
                ) from exc

            await self._assert_single_active(task_id)

            conc = max(1, min(16, int(row.concurrency or 4)))
            active_workers = await self._active_engine_workers_except(task_id)
            if active_workers + conc > self.global_worker_cap:
                raise APIError(
                    409,
                    "global_worker_cap_exceeded",
                    "Global worker cap would be exceeded",
                    {"global_worker_cap": self.global_worker_cap, "active_workers": active_workers, "requested": conc},
                )

            old_status = row.status
            old_sv = int(row.state_version or 0)
            expected_cas = int(expected_state_version) if expected_state_version is not None else old_sv
            mode = row.mode or "guided"
            policy_rev = int(row.policy_revision or 1)

            # Atomic CAS to running in one short transaction.
            async def _cas_start(session) -> None:
                await self._assert_single_active_tx(session, task_id)
                now = _utcnow()
                res = await session.execute(
                    update(Engagement)
                    .where(
                        Engagement.id == task_id,
                        Engagement.state_version == expected_cas,
                        Engagement.status == "draft",
                    )
                    .values(
                        status="running",
                        status_reason=None,
                        state_version=Engagement.state_version + 1,
                        started_at=func.coalesce(Engagement.started_at, now),
                        updated_at=now,
                    )
                    .returning(Engagement.state_version)
                )
                new_sv = res.scalar_one_or_none()
                if new_sv is None:
                    cur = await session.get(Engagement, task_id)
                    sv = int(cur.state_version or 0) if cur else 0
                    st = cur.status if cur else "missing"
                    raise APIError(
                        409,
                        "state_version_conflict",
                        "Task state changed concurrently",
                        {"current_state_version": sv, "state_version": sv, "current_status": st},
                    )
                await record_event(
                    session,
                    "task.status_changed",
                    engagement_id=task_id,
                    payload={
                        "task_id": task_id,
                        "from_status": old_status,
                        "to_status": "running",
                        "status_reason": None,
                        "state_version": int(new_sv),
                    },
                )
                await write_audit(
                    session,
                    action="task.start",
                    actor="operator",
                    target_type="engagement",
                    target_id=task_id,
                    diff={"from_status": old_status, "to_status": "running", "state_version": int(new_sv)},
                )

            await run_write_tx(self.session_factory, _cas_start)

            engine: TaskEngine | None = None
            try:
                await recover_running_intents(self.session_factory, engagement_id=task_id)
                engine = TaskEngine(
                    task_id,
                    session_factory=self.session_factory,
                    pool=pool,
                    tool_runtime=self.tool_runtime,
                    tool_gate=self.tool_gate,
                    approval_service=self.approval_service,
                    policy_gate=self.policy_gate,
                    mcp_manager=self.mcp_manager,
                    concurrency=conc,
                    data_dir=self.data_dir,
                    config=task_cfg,
                    mode=mode,
                    scope=sc,
                    policy_revision=policy_rev,
                    manager_ref=self,
                )
                engine.policy_center.update_config(task_cfg, mode=mode)
                self.engines[task_id] = engine
                engine._last_wake_seq = -1
                engine._wake_event.set()

                await engine.decomposer.ensure_goals(
                    task_id,
                    task_config=task_cfg,
                    cancel_event=engine.run_cancel_event,
                )
                await engine.start()
            except asyncio.CancelledError:
                self.engines.pop(task_id, None)
                if engine is not None:
                    with contextlib.suppress(Exception):
                        await engine.stop(mark_intents_interrupted=True, reason="start_cancelled")
                raise
            except UsageLimitExceeded as exc:
                self.engines.pop(task_id, None)
                if engine is not None:
                    engine.pausing_event.set()
                    with contextlib.suppress(Exception):
                        await engine.stop(mark_intents_interrupted=True, reason="budget_exhausted")
                with contextlib.suppress(Exception):
                    await self._emit_status_tx(
                        task_id,
                        to_status="paused",
                        status_reason="budget_exhausted",
                        audit_action="task.budget_pause",
                    )
                raise APIError(409, "budget_exhausted", "Task paused due to budget exhaustion") from exc
            except Exception as exc:
                self.engines.pop(task_id, None)
                if engine is not None:
                    with contextlib.suppress(Exception):
                        await engine.stop(mark_intents_interrupted=True, reason="start_failed")
                with contextlib.suppress(Exception):
                    await self._emit_status_tx(
                        task_id,
                        to_status="failed",
                        status_reason="start_failed",
                        audit_action="task.start_failed",
                    )
                logger.exception("start_task failed for %s", task_id)
                raise APIError(500, "task_start_failed", redact_text(str(exc))[:300] or "Task failed to start") from exc

            return await self._summary(task_id)

    async def pause_task(self, task_id: str, *, expected_state_version: int | None = None) -> dict[str, Any]:
        async with self._lock:
            row = await self._load_row(task_id)
            self._check_expected(row, expected_state_version)
            engine = self.engines.get(task_id)

            if row.status == "paused":
                if engine is not None:
                    engine.pausing_event.set()
                return self._summary_row(row)
            if row.status not in ("running", "starting", "pausing"):
                raise APIError(
                    409,
                    "invalid_transition",
                    "Task cannot be paused from its current status",
                    {"current_status": row.status},
                )

            # Synchronously block new worker claims and planner calls before DB write.
            if engine is not None:
                engine.pausing_event.set()

            if row.status != "pausing":
                await self._emit_status_tx(
                    task_id,
                    to_status="pausing",
                    status_reason=None,
                    expected_state_version=int(row.state_version or 0),
                    audit_action="task.pause_begin",
                )

            timeout_s = float((engine.config if engine else (row.config_json or {})).get("pause_drain_timeout_s", 15.0) or 15.0)
            timeout_s = max(0.2, min(60.0, timeout_s))
            if engine is not None:
                loop = asyncio.get_running_loop()
                deadline = loop.time() + timeout_s
                while engine.active_intent_ids and loop.time() < deadline and not engine.stop_event.is_set():
                    await asyncio.sleep(0.05)
                if engine.active_intent_ids and not engine.stop_event.is_set():
                    engine.run_cancel_event.set()
                    extra_deadline = loop.time() + 1.0
                    while engine.active_intent_ids and loop.time() < extra_deadline and not engine.stop_event.is_set():
                        await asyncio.sleep(0.05)
            else:
                # No live engine: mark leftover running intents interrupted so none remain running while paused.
                async def _int_tx(session) -> None:
                    now = _utcnow()
                    rows = list(
                        (
                            await session.execute(
                                update(Intent)
                                .where(Intent.engagement_id == task_id, Intent.status == "running")
                                .values(
                                    status="interrupted",
                                    error="paused_without_engine",
                                    finished_at=now,
                                    lease_expires_at=None,
                                    state_version=Intent.state_version + 1,
                                )
                                .returning(Intent.id)
                            )
                        ).all()
                    )
                    for (iid,) in rows:
                        await record_event(
                            session,
                            "intent.interrupted",
                            engagement_id=task_id,
                            payload={"intent_id": iid, "status": "interrupted", "error": "paused_without_engine"},
                        )

                await run_write_tx(self.session_factory, _int_tx)

            async def _final_tx(session) -> dict[str, Any]:
                fresh = await session.get(Engagement, task_id)
                if fresh is None:
                    raise APIError(404, "task_not_found", "Task not found")
                if fresh.archived_at is not None:
                    raise APIError(409, "task_read_only", "Archived assessment lifecycle records are read-only.")
                if fresh.status in ("pausing", "running") and not (engine is not None and engine.stop_event.is_set()):
                    from_status = fresh.status
                    fresh.status = "paused"
                    fresh.status_reason = None
                    fresh.state_version = int(fresh.state_version or 0) + 1
                    fresh.updated_at = _utcnow()
                    await record_event(
                        session,
                        "task.status_changed",
                        engagement_id=task_id,
                        payload={
                            "task_id": task_id,
                            "from_status": from_status,
                            "to_status": "paused",
                            "status_reason": None,
                            "state_version": int(fresh.state_version),
                        },
                    )
                return self._summary_row(fresh)

            summary = await run_write_tx(self.session_factory, _final_tx)
            await self._sandbox_stop_quietly(task_id)
            return summary

    async def resume_task(
        self,
        task_id: str,
        *,
        clear_emergency_stop: bool = False,
        expected_state_version: int | None = None,
    ) -> dict[str, Any]:
        async with self._lock:
            row = await self._load_row(task_id)
            self._check_expected(row, expected_state_version)

            if await self._global_stop_active():
                raise APIError(409, "emergency_stop_active", "Global emergency stop is active", {"scope": "global"})
            if bool(row.policy_stopped) and not clear_emergency_stop:
                raise APIError(
                    409,
                    "emergency_stop_active",
                    "Explicit clear_emergency_stop=true required to resume after emergency stop",
                )

            if row.status == "running" and self._engine_live(task_id) and not (row.policy_stopped and clear_emergency_stop):
                # Resume may clear cancellation and emergency state only after preflight.
                await self._execution_preflight_or_fail(task_id)
                eng = self.engines[task_id]
                eng.pausing_event.clear()
                if clear_emergency_stop:
                    eng.policy_center.clear_emergency_stop()
                    self.emergency_flags.pop(task_id, None)
                if eng.run_cancel_event.is_set():
                    eng.run_cancel_event = asyncio.Event()
                eng._budget_event_emitted = False
                eng._wake_event.set()
                await eng.notify_workers()
                return await self._summary(task_id)

            if row.status not in RESUMABLE_STATUSES and row.status != "pausing":
                raise APIError(
                    409,
                    "invalid_transition",
                    "Task cannot be resumed from its current status (use start for draft tasks)",
                    {"current_status": row.status},
                )

            await self._assert_single_active(task_id)
            await self._execution_preflight_or_fail(task_id)
            pool = await self._ensure_pool()
            if hasattr(pool, "reload_from_db"):
                await pool.reload_from_db()
            cfg_for_check = dict(row.config_json or {})
            if hasattr(pool, "resolve_profile"):
                try:
                    await pool.resolve_profile(role="planner", engagement_id=task_id, task_config=cfg_for_check)
                    await pool.resolve_profile(role="worker", engagement_id=task_id, task_config=cfg_for_check)
                except Exception as exc:
                    raise APIError(400, "llm_profile_required", "LLM profiles not available to resume task") from exc

            old_status = row.status

            async def _resume_tx(session) -> dict[str, Any]:
                await self._assert_single_active_tx(session, task_id)
                fresh = await session.get(Engagement, task_id)
                if fresh is None:
                    raise APIError(404, "task_not_found", "Task not found")
                if fresh.archived_at is not None:
                    raise APIError(409, "task_read_only", "Archived assessment lifecycle records are read-only.")
                if fresh.status not in RESUMABLE_STATUSES and fresh.status != "pausing":
                    raise APIError(409, "invalid_transition", "Task cannot be resumed from its current status")
                if fresh.policy_stopped and not clear_emergency_stop:
                    raise APIError(409, "emergency_stop_active", "Task policy_stopped requires explicit clear flag")
                from_status = fresh.status
                fresh.status = "running"
                fresh.status_reason = None
                fresh.closed_at = None
                fresh.state_version = int(fresh.state_version or 0) + 1
                fresh.updated_at = _utcnow()
                if clear_emergency_stop:
                    fresh.policy_stopped = False
                await session.flush()
                await record_event(
                    session,
                    "task.status_changed",
                    engagement_id=task_id,
                    payload={
                        "task_id": task_id,
                        "from_status": from_status,
                        "to_status": "running",
                        "status_reason": None,
                        "state_version": int(fresh.state_version),
                    },
                )
                if clear_emergency_stop:
                    await record_event(
                        session,
                        "policy.stop_cleared",
                        engagement_id=task_id,
                        actor="operator",
                        payload={"scope": task_id, "actor": "operator", "task_id": task_id},
                    )
                await write_audit(
                    session,
                    action="task.resume",
                    actor="operator",
                    target_type="engagement",
                    target_id=task_id,
                    diff={"clear_emergency_stop": bool(clear_emergency_stop), "from_status": old_status},
                )
                return {
                    "config": dict(fresh.config_json or {}),
                    "mode": fresh.mode or "guided",
                    "concurrency": int(fresh.concurrency or 4),
                    "scope_json": dict(fresh.scope_json or {}),
                    "policy_revision": int(fresh.policy_revision or 1),
                }

            snap = await run_write_tx(self.session_factory, _resume_tx)
            engine = self.engines.get(task_id)
            loops_running = engine is not None and engine.planner_task is not None and not engine.planner_task.done() and not engine.stop_event.is_set()

            if engine is None:
                engine = TaskEngine(
                    task_id,
                    session_factory=self.session_factory,
                    pool=pool,
                    tool_runtime=self.tool_runtime,
                    tool_gate=self.tool_gate,
                    approval_service=self.approval_service,
                    policy_gate=self.policy_gate,
                    mcp_manager=self.mcp_manager,
                    concurrency=max(1, min(16, snap["concurrency"])),
                    data_dir=self.data_dir,
                    config=snap["config"],
                    mode=snap["mode"],
                    scope=EngagementScope.from_dict(snap["scope_json"]),
                    policy_revision=snap["policy_revision"],
                    manager_ref=self,
                )
                self.engines[task_id] = engine

            engine.config = dict(snap["config"])
            engine.mode = snap["mode"]
            engine.concurrency = max(1, min(16, snap["concurrency"]))
            engine.concurrency_target = engine.concurrency
            engine.policy_center.update_config(snap["config"], mode=snap["mode"])
            engine.policy_center.apply_revision(EngagementScope.from_dict(snap["scope_json"]), snap["policy_revision"])
            if clear_emergency_stop:
                engine.policy_center.clear_emergency_stop()
                self.emergency_flags.pop(task_id, None)
            engine._budget_event_emitted = False
            engine.pausing_event.clear()
            engine.stop_event.clear()

            if not loops_running:
                await engine.start()

            engine.run_cancel_event = asyncio.Event()
            engine.pausing_event.clear()
            engine.stop_event.clear()
            engine._last_wake_seq = -1
            engine._last_wake_reason = "operator"
            engine._wake_event.set()
            await engine.notify_workers()
            return await self._summary(task_id)

    async def stop_task(self, task_id: str, *, expected_state_version: int | None = None) -> dict[str, Any]:
        async with self._lock:
            row = await self._load_row(task_id)
            self._check_expected(row, expected_state_version)
            if row.archived_at is not None or row.status in {"completed", "failed", "archived"}:
                raise APIError(
                    409,
                    "task_read_only",
                    "Historical assessment lifecycle records are read-only.",
                )
            engine = self.engines.pop(task_id, None)

            if row.status == "stopped" and engine is None:
                return self._summary_row(row)

            if engine is not None:
                engine.stop_event.set()
                engine.run_cancel_event.set()
                engine.pausing_event.set()

            if row.status != "stopping":
                try:
                    await self._emit_status_tx(
                        task_id,
                        to_status="stopping",
                        status_reason=None,
                        expected_state_version=int(row.state_version or 0),
                        reject_terminal=True,
                    )
                except APIError as exc:
                    if exc.code == "task_read_only":
                        raise

            if engine is not None:
                await engine.stop(mark_intents_interrupted=True, reason="operator_stop")
            else:
                async def _int_tx(session) -> None:
                    now = _utcnow()
                    rows = list(
                        (
                            await session.execute(
                                update(Intent)
                                .where(Intent.engagement_id == task_id, Intent.status == "running")
                                .values(
                                    status="interrupted",
                                    error="operator_stop",
                                    finished_at=now,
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
                            engagement_id=task_id,
                            payload={"intent_id": iid, "status": "interrupted", "error": "operator_stop", "attempts": int(attempts or 0)},
                        )

                await run_write_tx(self.session_factory, _int_tx)

            with contextlib.suppress(Exception):
                await self.approval_service.reject_pending_for_engagement(task_id, reason="task_stopped")

            try:
                stop_summary = await self._emit_status_tx(
                    task_id,
                    to_status="stopped",
                    status_reason="operator_stop",
                    audit_action="task.stop",
                    reject_terminal=True,
                )
                return stop_summary
            finally:
                await self._sandbox_stop_quietly(task_id)

    async def emergency_stop_task(self, task_id: str, *, actor: str = "operator") -> dict[str, Any]:
        # SYNCHRONOUS FIRST: set in-memory emergency flag before any DB I/O or await.
        self.emergency_flags[task_id] = True
        engine = self.engines.get(task_id)
        cancelled: list[asyncio.Task] = []
        if engine is not None:
            engine.policy_center.set_emergency_stop(actor=actor)
            cancelled = engine.emergency_halt(reason="emergency_stop", actor=actor)

        now = _utcnow()

        async def _tx(session) -> dict[str, Any]:
            row = await session.get(Engagement, task_id)
            if row is None:
                raise APIError(404, "task_not_found", "Task not found")
            if row.archived_at is not None or row.status in {"completed", "stopped", "failed", "archived"}:
                raise APIError(
                    409,
                    "task_read_only",
                    "Historical assessment lifecycle records are read-only.",
                )
            from_status = row.status
            row.policy_stopped = True
            row.status = "stopped"
            row.status_reason = "emergency_stop"
            row.state_version = int(row.state_version or 0) + 1
            row.updated_at = now
            new_sv = int(row.state_version or 0)

            rows = list(
                (
                    await session.execute(
                        update(Intent)
                        .where(Intent.engagement_id == task_id, Intent.status == "running")
                        .values(
                            status="interrupted",
                            error="emergency_stop",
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
                    engagement_id=task_id,
                    actor=actor,
                    payload={"intent_id": iid, "status": "interrupted", "error": "emergency_stop", "attempts": int(attempts or 0)},
                )
            await session.execute(
                update(WorkerRuntime)
                .where(WorkerRuntime.engagement_id == task_id)
                .values(status="stopped", current_intent_id=None, updated_at=now, last_heartbeat_at=now)
            )
            await record_event(
                session,
                "policy.emergency_stop",
                engagement_id=task_id,
                actor=actor,
                payload={"scope": task_id, "actor": actor, "task_id": task_id},
            )
            await record_event(
                session,
                "task.status_changed",
                engagement_id=task_id,
                actor=actor,
                payload={
                    "task_id": task_id,
                    "from_status": from_status,
                    "to_status": "stopped",
                    "status_reason": "emergency_stop",
                    "state_version": new_sv,
                },
            )
            await write_audit(
                session,
                action="task.emergency_stop",
                actor=actor,
                target_type="engagement",
                target_id=task_id,
                diff={"policy_stopped": True, "status": "stopped"},
            )
            return {
                "id": task_id,
                "task_id": task_id,
                "status": "stopped",
                "status_reason": "emergency_stop",
                "policy_stopped": True,
                "state_version": new_sv,
            }

        try:
            summary = await run_write_tx(self.session_factory, _tx)
        except APIError:
            if engine is None:
                self.emergency_flags.pop(task_id, None)
            raise
        with contextlib.suppress(Exception):
            await self.approval_service.reject_pending_for_engagement(task_id, reason="emergency_stop")
        if engine is not None:
            for st in engine.worker_states.values():
                st["status"] = "stopped"
                st["current_intent_id"] = None
        if cancelled:
            with contextlib.suppress(Exception):
                await asyncio.wait(cancelled, timeout=2.0)
        await self._sandbox_stop_quietly(task_id)
        return summary

    async def complete_task_manually(self, task_id: str, *, reason: str = "operator_completed") -> dict[str, Any]:
        await self._load_row(task_id)
        engine = self.engines.get(task_id)
        if engine is not None:
            summary = await engine.complete(reason=reason)
            if summary:
                await self._sandbox_stop_quietly(task_id)
                return summary

        now = _utcnow()

        async def _tx(session) -> dict[str, Any]:
            row = await session.get(Engagement, task_id)
            if row is None:
                raise APIError(404, "task_not_found", "Task not found")
            from_status = row.status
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
                engagement_id=task_id,
                payload={
                    "task_id": task_id,
                    "from_status": from_status,
                    "to_status": "completed",
                    "status_reason": reason,
                    "state_version": new_sv,
                },
            )
            await record_event(
                session,
                "task.completed",
                engagement_id=task_id,
                payload={"task_id": task_id, "status": "completed", "status_reason": reason, "state_version": new_sv},
            )
            rows = list(
                (
                    await session.execute(
                        update(Intent)
                        .where(Intent.engagement_id == task_id, Intent.status == "running")
                        .values(
                            status="interrupted",
                            error=reason[:300],
                            finished_at=now,
                            lease_expires_at=None,
                            state_version=Intent.state_version + 1,
                        )
                        .returning(Intent.id)
                    )
                ).all()
            )
            for (iid,) in rows:
                await record_event(
                    session,
                    "intent.interrupted",
                    engagement_id=task_id,
                    payload={"intent_id": iid, "status": "interrupted", "error": reason[:200]},
                )
            return self._summary_row(row)

        summary = await run_write_tx(self.session_factory, _tx)
        with contextlib.suppress(Exception):
            await self.approval_service.reject_pending_for_engagement(task_id, reason=reason)
        await self._sandbox_stop_quietly(task_id)
        return summary

    async def validate_worker_scale(self, task_id: str, new_concurrency: int) -> None:
        if isinstance(new_concurrency, bool) or not isinstance(new_concurrency, int) or not (1 <= new_concurrency <= 16):
            raise APIError(
                400,
                "invalid_concurrency",
                "Worker concurrency must be an integer between 1 and 16",
                {"min": 1, "max": 16},
            )
        other_workers = await self._active_engine_workers_except(task_id)
        if other_workers + new_concurrency > self.global_worker_cap:
            raise APIError(
                409,
                "global_worker_cap_exceeded",
                "Scaling workers would exceed global worker cap",
                {"global_worker_cap": self.global_worker_cap, "other_workers": other_workers},
            )

    async def scale_workers(self, task_id: str, new_concurrency: int) -> None:
        await self.validate_worker_scale(task_id, new_concurrency)
        n = int(new_concurrency)

        async def _db_tx(session) -> None:
            await session.execute(
                update(Engagement).where(Engagement.id == task_id).values(concurrency=n, updated_at=_utcnow())
            )

        await run_write_tx(self.session_factory, _db_tx)
        engine = self.engines.get(task_id)
        if engine is None or engine.stop_event.is_set():
            return

        engine.concurrency = n
        engine.concurrency_target = n

        def _wnum(wid: str) -> int:
            parts = wid.split("-", 1)
            return int(parts[1]) if len(parts) == 2 and parts[1].isdigit() else 0

        def _unstopped_wids() -> list[str]:
            out = []
            for wid, t in engine._workers.items():
                ev = engine.worker_stop_events.get(wid)
                if not t.done() and not (ev is not None and ev.is_set()):
                    out.append(wid)
            return sorted(out, key=_wnum)

        current = _unstopped_wids()
        if len(current) < n:
            for _ in range(n - len(current)):
                engine.spawn_worker()
            await engine.notify_workers()
        elif len(current) > n:
            for wid in current[:n]:
                ev = engine.worker_stop_events.get(wid)
                if ev is not None:
                    ev.clear()
            for wid in current[n:]:
                ev = engine.worker_stop_events.get(wid)
                if ev is not None:
                    ev.set()
            await engine.notify_workers()
            # Waking idle workers via condition makes excess loops exit promptly.
            with contextlib.suppress(Exception):
                async with engine.work_cond:
                    engine.work_cond.notify_all()

    async def emergency_stop_all(self, *, actor: str = "operator") -> dict[str, Any]:
        # Synchronous in-memory halt for all known engines before any await.
        self._global_emergency_stop = True
        cancelled: list[asyncio.Task] = []
        for tid, engine in list(self.engines.items()):
            self.emergency_flags[tid] = True
            engine.policy_center.set_emergency_stop(actor=actor)
            cancelled.extend(engine.emergency_halt(reason="emergency_stop", actor=actor))

        now = _utcnow()
        active_statuses = ("running", "starting", "pausing", "paused")

        async def _tx(session) -> tuple[int, list[str]]:
            stmt = sqlite_insert(AppSetting).values(
                key="global_emergency_stop",
                value_json={"v": True},
                is_secret=False,
                updated_at=now,
            )
            stmt = stmt.on_conflict_do_update(
                index_elements=["key"],
                set_={"value_json": {"v": True}, "updated_at": now},
            )
            await session.execute(stmt)

            eng_rows = list(
                (
                    await session.execute(
                        select(Engagement).where(Engagement.status.in_(active_statuses))
                    )
                ).scalars().all()
            )
            ids = [r.id for r in eng_rows]
            # Include live engines even if their DB status already differed (e.g. just created).
            extra_ids = [tid for tid in self.engines.keys() if tid not in ids]
            if extra_ids:
                more = list(
                    (await session.execute(select(Engagement).where(Engagement.id.in_(extra_ids)))).scalars().all()
                )
                for r in more:
                    eng_rows.append(r)
                    ids.append(r.id)

            for r in eng_rows:
                from_st = r.status
                r.policy_stopped = True
                r.status = "stopped"
                r.status_reason = "emergency_stop"
                r.state_version = int(r.state_version or 0) + 1
                r.updated_at = now
                await record_event(
                    session,
                    "task.status_changed",
                    engagement_id=r.id,
                    actor=actor,
                    payload={
                        "task_id": r.id,
                        "from_status": from_st,
                        "to_status": "stopped",
                        "status_reason": "emergency_stop",
                        "state_version": int(r.state_version),
                    },
                )

            if ids:
                int_rows = list(
                    (
                        await session.execute(
                            update(Intent)
                            .where(Intent.engagement_id.in_(ids), Intent.status == "running")
                            .values(
                                status="interrupted",
                                error="emergency_stop",
                                finished_at=now,
                                lease_expires_at=None,
                                state_version=Intent.state_version + 1,
                            )
                            .returning(Intent.id, Intent.engagement_id)
                        )
                    ).all()
                )
                for iid, eid_row in int_rows:
                    await record_event(
                        session,
                        "intent.interrupted",
                        engagement_id=eid_row,
                        actor=actor,
                        payload={"intent_id": iid, "status": "interrupted", "error": "emergency_stop"},
                    )

            await record_event(
                session,
                "policy.emergency_stop",
                engagement_id=None,
                actor=actor,
                payload={"scope": "global", "actor": actor, "stopped_tasks": len(ids)},
            )
            await write_audit(
                session,
                action="policy.emergency_stop_all",
                actor=actor,
                target_type="engagement",
                target_id="global",
                diff={"scope": "global", "stopped_tasks": len(ids)},
            )
            return len(ids), ids

        count, ids = await run_write_tx(self.session_factory, _tx)
        for tid in ids:
            with contextlib.suppress(Exception):
                await self.approval_service.reject_pending_for_engagement(tid, reason="emergency_stop")
        if cancelled:
            with contextlib.suppress(Exception):
                await asyncio.wait(cancelled, timeout=2.0)
        return {"scope": "global", "emergency_stop": True, "stopped": count, "stopped_tasks": count}

    async def clear_global_emergency_stop(self) -> dict[str, Any]:
        now = _utcnow()

        async def _tx(session) -> None:
            stmt = sqlite_insert(AppSetting).values(
                key="global_emergency_stop",
                value_json={"v": False},
                is_secret=False,
                updated_at=now,
            )
            stmt = stmt.on_conflict_do_update(
                index_elements=["key"],
                set_={"value_json": {"v": False}, "updated_at": now},
            )
            await session.execute(stmt)
            await record_event(
                session,
                "policy.stop_cleared",
                engagement_id=None,
                actor="operator",
                payload={"scope": "global", "actor": "operator"},
            )
            await write_audit(
                session,
                action="policy.stop_cleared",
                actor="operator",
                target_type="engagement",
                target_id="global",
                diff={"scope": "global"},
            )

        await run_write_tx(self.session_factory, _tx)
        self._global_emergency_stop = False
        return {"scope": "global", "emergency_stop": False, "cleared": True}

    def notify_task(self, task_id: str) -> None:
        """Synchronous post-commit wake hook for routers and graph tools."""
        engine = self.engines.get(task_id)
        if engine is None or engine.stop_event.is_set():
            return
        engine.wake_from_external("graph_change")

    async def update_task_scope(
        self,
        task_id: str,
        scope_dict: dict,
        *,
        expected_state_version: int | None = None,
        actor: str = "operator",
    ) -> dict[str, Any]:
        engine = self.engines.get(task_id)
        pc = engine.policy_center if engine is not None else None
        res = await apply_task_scope_change(
            self.session_factory,
            task_id,
            scope_dict,
            policy_center=pc,
            expected_state_version=expected_state_version,
            actor=actor,
        )
        self.notify_task(task_id)
        orch = self.sandbox_orchestrator
        if orch is not None and getattr(orch, "enabled", False):
            with contextlib.suppress(Exception):
                await orch.push_scope_update(task_id)
        return res

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        items = list(self.engines.items())
        if items:
            await asyncio.gather(
                *(eng.stop(mark_intents_interrupted=True, reason="server_shutdown") for _, eng in items),
                return_exceptions=True,
            )
        tids = [tid for tid, _ in items]
        for tid in tids:
            with contextlib.suppress(Exception):
                await self.approval_service.reject_pending_for_engagement(tid, reason="server_shutdown")

        if tids:
            now = _utcnow()

            async def _tx(session) -> None:
                rows = list(
                    (
                        await session.execute(
                            select(Engagement).where(Engagement.id.in_(tids), Engagement.status.in_(("running", "pausing", "starting")))
                        )
                    ).scalars().all()
                )
                for r in rows:
                    from_st = r.status
                    r.status = "interrupted"
                    r.status_reason = "server_shutdown"
                    r.state_version = int(r.state_version or 0) + 1
                    r.updated_at = now
                    await record_event(
                        session,
                        "task.status_changed",
                        engagement_id=r.id,
                        payload={
                            "task_id": r.id,
                            "from_status": from_st,
                            "to_status": "interrupted",
                            "status_reason": "server_shutdown",
                            "state_version": int(r.state_version),
                        },
                    )

            with contextlib.suppress(Exception):
                await run_write_tx(self.session_factory, _tx)

        self.engines.clear()
        if self._owns_pool and self.pool is not None:
            with contextlib.suppress(Exception):
                await self.pool.aclose()


__all__ = ["TaskManager"]
