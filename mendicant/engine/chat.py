"""Non-blocking chat run manager with serial per-session loops and SSE delta batches."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid
from datetime import datetime, timezone
from typing import Any, Callable

from sqlalchemy import or_, select, update
from sqlalchemy.exc import IntegrityError

from mendicant.agents.scope import EngagementScope
from mendicant.api.errors import APIError
from mendicant.db.models import (
    AppSetting,
    ChatMessage,
    ChatRun,
    ChatSession,
    Engagement,
    RoleConfig,
    SteeringAction,
)
from mendicant.db.tx import run_read_tx, run_write_tx
from mendicant.engine.graph_tools import (
    GRAPH_TOOL_DEFS,
    GRAPH_TOOL_NAMES,
    execute_graph_tool,
)
from mendicant.engine.policy_center import PolicyCenter
from mendicant.engine.steering import SteeringEngine
from mendicant.events.outbox import record_event
from mendicant.llm.prompts import get_default_prompt
from mendicant.llm.turn_runner import TurnRunner
from mendicant.llm.types import ToolDispatchResult
from mendicant.security.redaction import redact_text
from mendicant.tools.gate import ToolGate
from mendicant.tools.runtime import RealToolRuntime

logger = logging.getLogger("mendicant.engine.chat")

ACTIVE_RUN_STATUSES = ("queued", "running")
CHAT_TOOL_LIMIT = 15
CORE_TOOL_ORDER = ("bash", "http_request", "read_artifact", "write_artifact")


def _iso(value: Any) -> str | None:
    return value.isoformat() if value is not None and hasattr(value, "isoformat") else None


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def require_main_agent_session(row: ChatSession) -> None:
    """Reject execution writes to durable participant-only transcripts."""
    if row.kind == "retest" or row.participant_role not in (None, "main_agent"):
        raise APIError(
            409,
            "participant_route_required",
            "This is a read-only participant transcript. Use its oversight conversation for new messages.",
            {
                "participant_role": row.participant_role or "retester",
                "participant_subject_id": row.participant_subject_id,
                "task_id": row.engagement_id,
            },
        )


class _ActiveRunConflict(Exception):
    def __init__(self, run_id: str | None) -> None:
        super().__init__("chat run active")
        self.run_id = run_id


class ChatManager:
    """Runs chat agent turns in per-session background loops without blocking HTTP."""

    def __init__(
        self,
        session_factory,
        *,
        pool=None,
        tool_runtime=None,
        tool_gate=None,
        mcp_manager=None,
        task_waker: Callable[[str], None] | None = None,
        data_dir=None,
    ) -> None:
        self.session_factory = session_factory
        self.pool = pool
        self.mcp_manager = mcp_manager
        self.task_waker = task_waker
        self.data_dir = data_dir
        self.tool_runtime = (
            tool_runtime
            if tool_runtime is not None
            else RealToolRuntime(
                session_factory, allow_local_executor=False, mcp_manager=mcp_manager
            )
        )
        self.tool_gate = (
            tool_gate
            if tool_gate is not None
            else ToolGate(session_factory, runtime=self.tool_runtime)
        )
        self._session_tasks: dict[str, asyncio.Task] = {}
        self._revive_tasks: set[asyncio.Task] = set()
        self._active: dict[str, dict[str, Any]] = {}
        self._session_scopes: dict[str, dict[str, Any]] = {}
        self._closed = False

    async def _ensure_pool(self):
        if self.pool is None:
            from mendicant.llm.pool import LLMProfilePool

            self.pool = LLMProfilePool(self.session_factory)
        await self.pool.reload_from_db()
        return self.pool

    def _ensure_session_loop(self, session_id: str) -> None:
        if self._closed:
            return
        t = self._session_tasks.get(session_id)
        if t is None or t.done():
            self._session_tasks[session_id] = asyncio.create_task(
                self._session_loop(session_id), name=f"chat-run-{session_id[:12]}"
            )

    async def wake_session(self, session_id: str) -> None:
        self._ensure_session_loop(session_id)

    @staticmethod
    def _active_query(session_id: str):
        return (
            select(ChatRun)
            .where(ChatRun.session_id == session_id, ChatRun.status.in_(ACTIVE_RUN_STATUSES))
            .order_by(ChatRun.created_at.desc(), ChatRun.id.desc())
            .limit(1)
        )

    async def _find_active_run_id(self, session_id: str) -> str | None:
        async def _q(session):
            row = (await session.execute(self._active_query(session_id))).scalars().first()
            return row.id if row is not None else None

        return await run_read_tx(self.session_factory, _q)

    async def enqueue_message(
        self,
        session_id: str,
        *,
        content: str,
        steer_mode: bool = False,
        steer_active_run: bool = False,
        image_artifact_ids: list[str] | None = None,
    ) -> dict:
        if not isinstance(content, str) or not (1 <= len(content) <= 20000) or not content.strip():
            raise APIError(400, "invalid_content", "content must be 1..20000 non-empty characters")

        async def _load_session(session):
            row = await session.get(ChatSession, session_id)
            if row is None:
                return None
            require_main_agent_session(row)
            return (row.engagement_id, bool(row.archived))

        info = await run_read_tx(self.session_factory, _load_session)
        if info is None:
            raise APIError(404, "chat_session_not_found", "Chat session not found")
        engagement_id, archived = info
        if archived:
            raise APIError(409, "session_archived", "Chat session is archived")

        if steer_mode:
            action_dict = SteeringEngine.classify(
                content, has_engagement=bool(engagement_id)
            )

            async def _steer_tx(session):
                msg = ChatMessage(
                    session_id=session_id,
                    role="user",
                    content=content,
                    payload={"steer_mode": True},
                )
                session.add(msg)
                await session.flush()
                sa = SteeringAction(
                    id=str(uuid.uuid4()),
                    session_id=session_id,
                    engagement_id=engagement_id,
                    status="pending",
                    action_json=action_dict,
                )
                session.add(sa)
                await session.flush()
                await record_event(
                    session,
                    "chat.message_created",
                    engagement_id=engagement_id,
                    session_id=session_id,
                    payload={
                        "session_id": session_id,
                        "message_id": msg.id,
                        "role": "user",
                        "run_id": None,
                    },
                )
                return msg.id, sa.id

            msg_id, action_id = await run_write_tx(self.session_factory, _steer_tx)
            return {
                "run_id": None,
                "message_id": msg_id,
                "steering_action_id": action_id,
                "steering_action": action_dict,
            }

        if steer_active_run:
            active_id = await self._find_active_run_id(session_id)
            if active_id is not None:

                async def _steer_active_tx(session):
                    still = (
                        await session.execute(self._active_query(session_id))
                    ).scalars().first()
                    if still is None:
                        return None
                    msg = ChatMessage(
                        session_id=session_id,
                        run_id=still.id,
                        role="user",
                        content=content,
                        payload={"steered_into_run": True},
                    )
                    session.add(msg)
                    await session.flush()
                    await record_event(
                        session,
                        "chat.message_created",
                        engagement_id=engagement_id,
                        session_id=session_id,
                        payload={
                            "session_id": session_id,
                            "message_id": msg.id,
                            "role": "user",
                            "run_id": still.id,
                        },
                    )
                    return msg.id, still.id

                steered_res = await run_write_tx(self.session_factory, _steer_active_tx)
                if steered_res is not None:
                    msg_id, active_id = steered_res
                    entry = self._active.get(session_id)
                    if entry is not None and entry.get("run_id") == active_id:
                        entry["operator_messages"].put_nowait(content)
                    return {"run_id": active_id, "message_id": msg_id, "steered": True}

        entry = self._active.get(session_id)
        if entry is not None and entry.get("run_id"):
            self._ensure_session_loop(session_id)
            raise APIError(
                409,
                "chat_run_active",
                "A chat run is already active for this session",
                {"active_run_id": entry["run_id"]},
            )

        run_id = str(uuid.uuid4())

        async def _new_run_tx(session):
            sess = await session.get(ChatSession, session_id)
            if sess is None:
                raise APIError(404, "chat_session_not_found", "Chat session not found")
            require_main_agent_session(sess)
            active = (await session.execute(self._active_query(session_id))).scalars().first()
            if active is not None:
                raise _ActiveRunConflict(active.id)
            msg = ChatMessage(
                session_id=session_id,
                run_id=run_id,
                role="user",
                content=content,
                payload={"image_artifact_ids": list(image_artifact_ids or [])},
            )
            session.add(msg)
            await session.flush()
            cr = ChatRun(
                id=run_id,
                session_id=session_id,
                status="queued",
                prompt_message_id=msg.id,
                created_at=_utcnow(),
            )
            session.add(cr)
            await record_event(
                session,
                "chat.message_created",
                engagement_id=sess.engagement_id,
                session_id=session_id,
                payload={
                    "session_id": session_id,
                    "message_id": msg.id,
                    "role": "user",
                    "run_id": run_id,
                },
            )
            return msg.id

        try:
            msg_id = await run_write_tx(self.session_factory, _new_run_tx)
        except _ActiveRunConflict as exc:
            self._ensure_session_loop(session_id)
            raise APIError(
                409,
                "chat_run_active",
                "A chat run is already active for this session",
                {"active_run_id": exc.run_id},
            ) from exc
        except IntegrityError as exc:
            self._ensure_session_loop(session_id)
            active_id = await self._find_active_run_id(session_id)
            raise APIError(
                409,
                "chat_run_active",
                "A chat run is already active for this session",
                {"active_run_id": active_id},
            ) from exc

        self._ensure_session_loop(session_id)
        return {"run_id": run_id, "message_id": msg_id}

    async def _claim_next_run(self, session_id: str) -> dict[str, Any] | None:
        async def _tx(session):
            now = _utcnow()
            stmt = (
                update(ChatRun)
                .where(
                    ChatRun.id
                    == select(ChatRun.id)
                    .where(ChatRun.session_id == session_id, ChatRun.status == "queued")
                    .order_by(ChatRun.created_at.asc(), ChatRun.id.asc())
                    .limit(1)
                    .scalar_subquery(),
                    ChatRun.status == "queued",
                )
                .values(status="running", started_at=now)
                .returning(ChatRun.id, ChatRun.prompt_message_id)
            )
            row = (await session.execute(stmt)).first()
            if row is None:
                return None
            run_id, prompt_message_id = row[0], row[1]
            sess = await session.get(ChatSession, session_id)
            eid = sess.engagement_id if sess is not None else None
            await record_event(
                session,
                "chat.run_started",
                engagement_id=eid,
                session_id=session_id,
                payload={"session_id": session_id, "run_id": run_id},
            )
            return {
                "run_id": run_id,
                "prompt_message_id": prompt_message_id,
                "engagement_id": eid,
            }

        return await run_write_tx(self.session_factory, _tx)

    def _schedule_queued_revival(self, session_id: str) -> None:
        if self._closed:
            return

        async def _check_and_revive() -> None:
            try:
                async def _q(session):
                    return await session.scalar(
                        select(ChatRun.id)
                        .where(ChatRun.session_id == session_id, ChatRun.status == "queued")
                        .limit(1)
                    )

                queued_id = await run_read_tx(self.session_factory, _q)
                if queued_id is not None and not self._closed:
                    self._ensure_session_loop(session_id)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - revival check is best-effort
                logger.warning(
                    "chat revival check failed for session %s: %s", session_id, exc
                )

        task = asyncio.create_task(
            _check_and_revive(), name=f"chat-revive-{session_id[:12]}"
        )
        self._revive_tasks.add(task)
        task.add_done_callback(self._revive_tasks.discard)

    async def _cancel_running_on_loop_exit(
        self, session_id: str, *, error: str | None
    ) -> None:
        async def _tx(session):
            rows = list(
                (
                    await session.execute(
                        select(ChatRun).where(
                            ChatRun.session_id == session_id,
                            ChatRun.status == "running",
                        )
                    )
                )
                .scalars()
                .all()
            )
            if not rows:
                return
            now = _utcnow()
            eid = await session.scalar(
                select(ChatSession.engagement_id).where(ChatSession.id == session_id)
            )
            for r in rows:
                r.status = "cancelled"
                r.finished_at = now
                r.error = error
            await session.flush()
            for r in rows:
                await record_event(
                    session,
                    "chat.run_cancelled",
                    engagement_id=eid,
                    session_id=session_id,
                    payload={"session_id": session_id, "run_id": r.id, "error": error},
                )

        await run_write_tx(self.session_factory, _tx)

    async def _session_loop(self, session_id: str) -> None:
        try:
            while True:
                if self._closed:
                    break
                try:
                    claimed = await self._claim_next_run(session_id)
                    if claimed is None:
                        await asyncio.sleep(0.2)
                        if self._closed:
                            break
                        claimed = await self._claim_next_run(session_id)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - retry transient claim errors
                    logger.warning(
                        "chat claim failed for session %s: %s", session_id, exc
                    )
                    await asyncio.wait_for(asyncio.sleep(0.5), timeout=1.0)
                    continue
                if claimed is None:
                    break
                run_id = claimed["run_id"]
                cancel_event = asyncio.Event()
                entry = {
                    "run_id": run_id,
                    "partial_text": "",
                    "cancel_event": cancel_event,
                    "operator_messages": asyncio.Queue(),
                    "approval_ids": [],
                    "started_at": _iso(_utcnow()),
                }
                self._active[session_id] = entry
                try:
                    await self._execute_run(session_id, run_id, entry)
                except asyncio.CancelledError:
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        task = asyncio.create_task(
                            self._finish_cancelled(
                                session_id,
                                run_id,
                                error="server_shutdown" if self._closed else None,
                            )
                        )
                        await asyncio.shield(task)
                    raise
                except Exception as exc:  # noqa: BLE001 - never wedge session index
                    logger.warning("chat run %s failed unexpectedly: %s", run_id, exc)
                    with contextlib.suppress(Exception):
                        await self._finish_failed(
                            session_id, run_id, redact_text(str(exc))[:1500]
                        )
                finally:
                    if self._active.get(session_id, {}).get("run_id") == run_id:
                        self._active.pop(session_id, None)
        except asyncio.CancelledError:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                cleanup = asyncio.create_task(
                    self._cancel_running_on_loop_exit(
                        session_id,
                        error="server_shutdown" if self._closed else None,
                    )
                )
                await asyncio.shield(cleanup)
            raise
        finally:
            if self._session_tasks.get(session_id) is asyncio.current_task():
                self._session_tasks.pop(session_id, None)
            if not self._closed:
                self._schedule_queued_revival(session_id)

    async def _load_run_context(self, session_id: str, run_id: str) -> dict[str, Any] | None:
        async def _q(session):
            run_row = await session.get(ChatRun, run_id)
            sess = await session.get(ChatSession, session_id)
            if run_row is None or sess is None:
                return None
            eng_data = None
            if sess.engagement_id:
                eng = await session.get(Engagement, sess.engagement_id)
                if eng is not None:
                    eng_data = {
                        "scope_json": dict(eng.scope_json or {}),
                        "policy_revision": int(eng.policy_revision or 1),
                        "config_json": dict(eng.config_json or {}),
                    }
            rc = await session.get(RoleConfig, "main_agent")
            rc_data = None
            if rc is not None:
                rc_data = {
                    "system_prompt": rc.system_prompt,
                    "temperature": rc.temperature,
                    "max_steps": rc.max_steps,
                }
            msgs = list(
                (
                    await session.execute(
                        select(ChatMessage)
                        .where(ChatMessage.session_id == session_id)
                        .order_by(ChatMessage.id.asc())
                    )
                )
                .scalars()
                .all()
            )
            history = []
            for m in msgs:
                payload = m.payload if isinstance(m.payload, dict) else {}
                if payload.get("steer_mode"):
                    continue
                if m.role not in ("user", "assistant"):
                    continue
                if not m.content or not str(m.content).strip():
                    continue
                history.append({"role": m.role, "content": m.content})
            while history and history[0]["role"] != "user":
                history.pop(0)
            return {
                "run_status": run_row.status,
                "engagement_id": sess.engagement_id,
                "mode": sess.mode or "guided",
                "llm_profile_id": sess.llm_profile_id,
                "engagement": eng_data,
                "role_config": rc_data,
                "history": history,
            }

        return await run_read_tx(self.session_factory, _q)

    def _build_tool_defs(self, ext_defs: list[Any], engagement_id: str | None) -> list[Any]:
        graph_defs = [
            t
            for t in GRAPH_TOOL_DEFS
            if engagement_id is not None
            or t.name not in ("record_fact", "get_worker_trace")
        ]
        ext_unique: list[Any] = []
        seen: set[str] = set()
        for d in ext_defs:
            if d.name in GRAPH_TOOL_NAMES or getattr(d, "namespaced_name", "") in GRAPH_TOOL_NAMES:
                continue
            if d.name in seen:
                continue
            seen.add(d.name)
            ext_unique.append(d)
        core: list[Any] = []
        for name in CORE_TOOL_ORDER:
            for d in ext_unique:
                if d.name == name:
                    core.append(d)
                    break
        others = [d for d in ext_unique if d.name not in CORE_TOOL_ORDER]
        combined = graph_defs + core + others
        return combined[:CHAT_TOOL_LIMIT]

    async def _execute_run(
        self, session_id: str, run_id: str, entry: dict[str, Any]
    ) -> None:
        cancel_event: asyncio.Event = entry["cancel_event"]
        ctx = await self._load_run_context(session_id, run_id)
        if ctx is None:
            return
        if ctx["run_status"] == "cancelled":
            return
        if cancel_event.is_set():
            await self._finish_cancelled(session_id, run_id)
            return

        eid = ctx["engagement_id"]
        mode = ctx["mode"]
        eng_info = ctx["engagement"] or {}
        eng_config = dict(eng_info.get("config_json") or {})
        if eid is not None:
            scope_dict = eng_info.get("scope_json") or {}
            revision = int(eng_info.get("policy_revision") or 1)
            task_config = eng_config or None
        else:
            scope_dict = await self.get_scope_dict(session_id)
            revision = 1
            task_config = None
        try:
            chat_scope = EngagementScope.from_dict(scope_dict)
        except (ValueError, TypeError):
            chat_scope = EngagementScope()

        policy_center = PolicyCenter(
            chat_scope,
            revision=revision,
            mode=mode,
            always_ask_categories=list(eng_config.get("always_ask_categories") or []),
        )
        rc = ctx["role_config"] or {}
        system_prompt = rc.get("system_prompt") or get_default_prompt("main_agent")
        max_tool_calls = 48
        if rc.get("max_steps") is not None:
            try:
                ms = int(rc["max_steps"])
                if 1 <= ms <= 200:
                    max_tool_calls = ms
            except (TypeError, ValueError):
                pass
        temperature = rc.get("temperature")

        pool = await self._ensure_pool()
        resolved = await pool.resolve_profile(
            role="main_agent",
            profile_id=ctx["llm_profile_id"],
            engagement_id=eid,
            task_config=task_config,
        )
        model_name = getattr(resolved, "model", None)
        ext_defs = await self.tool_runtime.list_tool_defs(engagement_id=eid)
        tool_defs = self._build_tool_defs(list(ext_defs or []), eid)
        tool_schemas = [t.to_openai_schema() for t in tool_defs]

        worker_id = f"chat:{session_id[:8]}"
        chat_state: dict[str, Any] = {"asset_ids": []}
        waker = self.task_waker
        domain_cb = None
        if waker is not None and eid is not None:

            def domain_cb() -> None:
                res = waker(eid)
                if asyncio.iscoroutine(res):
                    asyncio.get_running_loop().create_task(res)

        def on_gate_event(evt: Any) -> None:
            if not isinstance(evt, dict):
                return
            etype = evt.get("type")
            aid = evt.get("approval_id") or (
                (evt.get("payload") or {}).get("approval_id")
                if isinstance(evt.get("payload"), dict)
                else None
            )
            if etype == "approval_requested" and aid:
                if aid not in entry["approval_ids"]:
                    entry["approval_ids"].append(aid)
            elif etype == "approval_resolved" and aid and aid in entry["approval_ids"]:
                entry["approval_ids"].remove(aid)

        async def chat_dispatch(invocation, **kwargs) -> ToolDispatchResult:
            if invocation.name in GRAPH_TOOL_NAMES:
                return await execute_graph_tool(
                    invocation.name,
                    invocation.arguments,
                    session_factory=self.session_factory,
                    engagement_id=eid,
                    intent_id=None,
                    session_id=session_id,
                    run_id=run_id,
                    worker_id=worker_id,
                    scope=policy_center.scope,
                    actor="chat_main_agent",
                    context_state=chat_state,
                    on_domain_change=domain_cb,
                )
            return await self.tool_gate.invoke(
                invocation,
                context=policy_center.context_for(eid, None, chat=True, session_id=session_id),
                worker_id=worker_id,
                session_id=session_id,
                cancel_event=cancel_event,
                actor="chat_main_agent",
                event_callback=on_gate_event,
            )

        flush_lock = asyncio.Lock()
        pending_delta: list[str] = []
        streamed_text = ""
        last_flush_t = [asyncio.get_running_loop().time()]
        run_done = False

        async def flush_pending() -> None:
            async with flush_lock:
                if not pending_delta:
                    return
                chunk = "".join(pending_delta)

                async def _batch_tx(session):
                    await record_event(
                        session,
                        "chat.delta_batch",
                        engagement_id=eid,
                        session_id=session_id,
                        payload={
                            "session_id": session_id,
                            "run_id": run_id,
                            "text_delta": chunk,
                        },
                    )

                await run_write_tx(self.session_factory, _batch_tx)
                pending_delta.clear()
                last_flush_t[0] = asyncio.get_running_loop().time()

        async def flush_with_retry() -> None:
            for attempt in range(3):
                try:
                    await flush_pending()
                    return
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - retry transient write errors
                    if attempt < 2:
                        await asyncio.sleep(0.1 * (2 ** attempt))
                    else:
                        logger.warning(
                            "chat delta flush failed after 3 attempts for run %s: %s",
                            run_id,
                            exc,
                        )

        async def flusher_loop() -> None:
            while not run_done:
                await asyncio.sleep(0.2)
                if run_done:
                    break
                try:
                    await flush_pending()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - final flush retries pending
                    logger.warning("chat delta flush transient error: %s", exc)

        flusher_task = asyncio.create_task(flusher_loop(), name=f"chat-flush-{run_id[:12]}")
        final_text = ""
        failure_error: str | None = None
        was_cancelled = False
        try:
            runner = TurnRunner(pool, tool_dispatcher=chat_dispatch)
            async for ev in runner.run(
                role="main_agent",
                system_prompt=system_prompt,
                messages=ctx["history"],
                tools=tool_schemas,
                profile_id=ctx["llm_profile_id"],
                mode=mode,
                engagement_id=eid,
                session_id=session_id,
                intent_id=None,
                max_tool_calls=max_tool_calls,
                cancel_event=cancel_event,
                operator_messages=entry["operator_messages"],
                max_tokens=None,
                temperature=temperature,
                task_config=task_config,
            ):
                etype = ev.get("type") or ev.get("event")
                if etype == "assistant_delta":
                    piece = ev.get("text") or ev.get("delta") or ""
                    if piece:
                        async with flush_lock:
                            pending_delta.append(piece)
                            streamed_text += piece
                            entry["partial_text"] = streamed_text
                            now_m = asyncio.get_running_loop().time()
                            due = now_m - last_flush_t[0] >= 0.2
                        if due:
                            try:
                                await flush_pending()
                            except asyncio.CancelledError:
                                raise
                            except Exception as exc:  # noqa: BLE001 - keep pending deltas
                                logger.warning(
                                    "chat delta flush transient error: %s", exc
                                )
                elif etype == "turn_completed":
                    final_text = ev.get("content") or streamed_text
                elif etype == "turn_failed":
                    failure_error = str(ev.get("error") or "chat turn failed")
                elif etype == "turn_cancelled":
                    was_cancelled = True
        except asyncio.CancelledError:
            run_done = True
            flusher_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await flusher_task
            raise
        except Exception as exc:  # noqa: BLE001 - convert unexpected runner error to failed row
            failure_error = str(exc)
        finally:
            run_done = True
            flusher_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await flusher_task

        await flush_with_retry()

        if cancel_event.is_set() or was_cancelled:
            try:
                await self._finish_cancelled(
                    session_id, run_id, partial_text=streamed_text, model_name=model_name
                )
            except IntegrityError:
                logger.debug("session removed before cancelled run persisted")
            return

        if failure_error is not None:
            err = redact_text(str(failure_error))[:1500]
            try:
                await self._finish_failed(
                    session_id,
                    run_id,
                    err,
                    partial_text=streamed_text,
                    model_name=model_name,
                )
            except IntegrityError:
                logger.debug("session removed before failed run persisted")
            return

        # Non-stream or prefix remainder: emit before final message/run tx so IDs order.
        if streamed_text == "" and final_text:
            async with flush_lock:
                pending_delta.append(final_text)
                streamed_text += final_text
            await flush_with_retry()
        elif final_text.startswith(streamed_text) and len(final_text) > len(streamed_text):
            suffix = final_text[len(streamed_text):]
            async with flush_lock:
                pending_delta.append(suffix)
                streamed_text += suffix
            await flush_with_retry()
        elif streamed_text and final_text != streamed_text:
            logger.warning(
                "chat run %s final text diverged from streamed deltas (%d vs %d chars)",
                run_id,
                len(final_text),
                len(streamed_text),
            )

        canonical_content = streamed_text if streamed_text else final_text
        payload = {"model": model_name, "partial": False}

        async def _complete_tx(session):
            cur_status = await session.scalar(
                select(ChatRun.status).where(ChatRun.id == run_id)
            )
            if cur_status not in ACTIVE_RUN_STATUSES:
                return False
            msg = ChatMessage(
                session_id=session_id,
                run_id=run_id,
                role="assistant",
                content=canonical_content or "",
                payload=payload,
            )
            session.add(msg)
            await session.flush()
            now = _utcnow()
            res = await session.execute(
                update(ChatRun)
                .where(ChatRun.id == run_id, ChatRun.status.in_(ACTIVE_RUN_STATUSES))
                .values(status="completed", finished_at=now)
            )
            if int(res.rowcount or 0) != 1:
                raise _ActiveRunConflict(run_id)
            await record_event(
                session,
                "chat.message_created",
                engagement_id=eid,
                session_id=session_id,
                payload={
                    "session_id": session_id,
                    "message_id": msg.id,
                    "role": "assistant",
                    "run_id": run_id,
                },
            )
            await record_event(
                session,
                "chat.run_completed",
                engagement_id=eid,
                session_id=session_id,
                payload={"session_id": session_id, "run_id": run_id},
            )
            return True

        try:
            await run_write_tx(self.session_factory, _complete_tx)
        except IntegrityError:
            logger.debug("session removed before completed run persisted")
        except Exception as exc:  # noqa: BLE001 - fall back to failed status
            logger.warning("chat complete tx failed for %s: %s", run_id, exc)
            with contextlib.suppress(Exception):
                await self._finish_failed(
                    session_id, run_id, redact_text(str(exc))[:1500]
                )

    async def _finish_cancelled(
        self,
        session_id: str,
        run_id: str,
        *,
        partial_text: str = "",
        model_name: str | None = None,
        error: str | None = None,
    ) -> None:
        async def _q(session):
            eid = await session.scalar(
                select(ChatSession.engagement_id).where(ChatSession.id == session_id)
            )
            msg = None
            if partial_text:
                msg = ChatMessage(
                    session_id=session_id,
                    run_id=run_id,
                    role="assistant",
                    content=partial_text,
                    payload={"model": model_name, "partial": True},
                )
                session.add(msg)
                await session.flush()
            res = await session.execute(
                update(ChatRun)
                .where(ChatRun.id == run_id, ChatRun.status.in_(ACTIVE_RUN_STATUSES))
                .values(status="cancelled", finished_at=_utcnow(), error=error)
            )
            if int(res.rowcount or 0) == 1:
                await record_event(
                    session,
                    "chat.run_cancelled",
                    engagement_id=eid,
                    session_id=session_id,
                    payload={"session_id": session_id, "run_id": run_id},
                )
            if msg is not None:
                await record_event(
                    session,
                    "chat.message_created",
                    engagement_id=eid,
                    session_id=session_id,
                    payload={
                        "session_id": session_id,
                        "message_id": msg.id,
                        "role": "assistant",
                        "run_id": run_id,
                    },
                )

        with contextlib.suppress(IntegrityError):
            await run_write_tx(self.session_factory, _q)

    async def _finish_failed(
        self,
        session_id: str,
        run_id: str,
        error: str,
        *,
        partial_text: str = "",
        model_name: str | None = None,
    ) -> None:
        safe_err = redact_text(str(error))[:1500]

        async def _q(session):
            eid = await session.scalar(
                select(ChatSession.engagement_id).where(ChatSession.id == session_id)
            )
            msg = None
            if partial_text:
                msg = ChatMessage(
                    session_id=session_id,
                    run_id=run_id,
                    role="assistant",
                    content=partial_text,
                    payload={"model": model_name, "partial": True},
                )
                session.add(msg)
                await session.flush()
            res = await session.execute(
                update(ChatRun)
                .where(ChatRun.id == run_id, ChatRun.status.in_(ACTIVE_RUN_STATUSES))
                .values(status="failed", error=safe_err, finished_at=_utcnow())
            )
            if int(res.rowcount or 0) == 1:
                await record_event(
                    session,
                    "chat.run_failed",
                    engagement_id=eid,
                    session_id=session_id,
                    payload={
                        "session_id": session_id,
                        "run_id": run_id,
                        "error": safe_err[:300],
                    },
                )
            if msg is not None:
                await record_event(
                    session,
                    "chat.message_created",
                    engagement_id=eid,
                    session_id=session_id,
                    payload={
                        "session_id": session_id,
                        "message_id": msg.id,
                        "role": "assistant",
                        "run_id": run_id,
                    },
                )

        await run_write_tx(self.session_factory, _q)

    async def active_run_info(self, session_id: str) -> dict:
        async def _q(session):
            sess = await session.get(ChatSession, session_id)
            if sess is None:
                raise APIError(404, "chat_session_not_found", "Chat session not found")
            row = (await session.execute(self._active_query(session_id))).scalars().first()
            if row is None:
                return None
            return {
                "id": row.id,
                "run_id": row.id,
                "status": row.status,
                "started_at": _iso(row.started_at),
                "created_at": _iso(row.created_at),
                "prompt_message_id": row.prompt_message_id,
            }

        run_dict = await run_read_tx(self.session_factory, _q)
        partial = ""
        approvals: list[str] = []
        if run_dict is not None:
            entry = self._active.get(session_id)
            if entry is not None and entry.get("run_id") == run_dict["id"]:
                partial = entry.get("partial_text", "") or ""
                approvals = list(entry.get("approval_ids") or [])
        return {
            "active_run": run_dict,
            "run": run_dict,
            "partial_text": partial,
            "pending_approval_ids": approvals,
        }

    async def cancel_run(self, run_id: str) -> dict:
        async def _load(session):
            row = await session.get(ChatRun, run_id)
            if row is None:
                return None
            return (row.session_id, row.status)

        info = await run_read_tx(self.session_factory, _load)
        if info is None:
            raise APIError(404, "chat_run_not_found", "Chat run not found")
        session_id, status = info
        if status not in ACTIVE_RUN_STATUSES:
            return {"run_id": run_id, "status": status}

        entry = self._active.get(session_id)
        if entry is not None and entry.get("run_id") == run_id:
            entry["cancel_event"].set()

        if status == "queued":
            async def _cancel_queued_tx(session):
                res = await session.execute(
                    update(ChatRun)
                    .where(ChatRun.id == run_id, ChatRun.status == "queued")
                    .values(status="cancelled", finished_at=_utcnow())
                )
                if int(res.rowcount or 0) == 1:
                    eid = await session.scalar(
                        select(ChatSession.engagement_id).where(
                            ChatSession.id == session_id
                        )
                    )
                    await record_event(
                        session,
                        "chat.run_cancelled",
                        engagement_id=eid,
                        session_id=session_id,
                        payload={"session_id": session_id, "run_id": run_id},
                    )
                    return True
                return False

            cancelled = await run_write_tx(self.session_factory, _cancel_queued_tx)
            if cancelled:
                return {"run_id": run_id, "status": "cancelled"}

        entry = self._active.get(session_id)
        if entry is not None and entry.get("run_id") == run_id:
            entry["cancel_event"].set()
        else:
            # Running row with no local executor entry (e.g. external writer race).
            async def _cancel_orphan_tx(session):
                res = await session.execute(
                    update(ChatRun)
                    .where(ChatRun.id == run_id, ChatRun.status == "running")
                    .values(status="cancelled", finished_at=_utcnow())
                )
                if int(res.rowcount or 0) == 1:
                    eid = await session.scalar(
                        select(ChatSession.engagement_id).where(
                            ChatSession.id == session_id
                        )
                    )
                    await record_event(
                        session,
                        "chat.run_cancelled",
                        engagement_id=eid,
                        session_id=session_id,
                        payload={"session_id": session_id, "run_id": run_id},
                    )
                    return True
                return False

            with contextlib.suppress(Exception):
                if await run_write_tx(self.session_factory, _cancel_orphan_tx):
                    return {"run_id": run_id, "status": "cancelled"}

        deadline = asyncio.get_running_loop().time() + 2.5
        current = status
        while asyncio.get_running_loop().time() < deadline:
            current = await run_read_tx(
                self.session_factory,
                lambda s: s.scalar(select(ChatRun.status).where(ChatRun.id == run_id)),
            )
            if current is None or current not in ACTIVE_RUN_STATUSES:
                return {"run_id": run_id, "status": current or "cancelled"}
            await asyncio.sleep(0.05)
        return {"run_id": run_id, "status": current}

    async def get_scope_dict(self, session_id: str) -> dict:
        if session_id in self._session_scopes:
            return dict(self._session_scopes[session_id])
        key = f"chat_scope:{session_id}"

        async def _q(session):
            row = await session.get(AppSetting, key)
            if row is not None and isinstance(row.value_json, dict):
                val = row.value_json.get("v")
                if isinstance(val, dict):
                    return dict(val)
            return {}

        scope = await run_read_tx(self.session_factory, _q)
        self._session_scopes[session_id] = dict(scope)
        return dict(scope)

    def set_cached_scope(self, session_id: str, scope_dict: dict) -> None:
        self._session_scopes[session_id] = dict(scope_dict or {})

    async def forget_session(self, session_id: str) -> None:
        self._session_scopes.pop(session_id, None)
        entry = self._active.pop(session_id, None)
        if entry is not None and "cancel_event" in entry:
            entry["cancel_event"].set()
        task = self._session_tasks.get(session_id)
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception, asyncio.TimeoutError):
                await asyncio.wait_for(asyncio.shield(task), timeout=3.0)
        if self._session_tasks.get(session_id) is task:
            self._session_tasks.pop(session_id, None)

    async def aclose(self) -> None:
        self._closed = True
        for entry in list(self._active.values()):
            ev = entry.get("cancel_event")
            if ev is not None:
                ev.set()
        sids = set(self._session_tasks.keys()) | set(self._active.keys())
        active_run_ids = {
            str(entry["run_id"])
            for entry in self._active.values()
            if isinstance(entry, dict) and entry.get("run_id")
        }
        tasks = [t for t in self._session_tasks.values() if not t.done()]
        for t in tasks:
            t.cancel()
        if tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.gather(*tasks, return_exceptions=True)
        revive_tasks = [t for t in self._revive_tasks if not t.done()]
        for t in revive_tasks:
            t.cancel()
        if revive_tasks:
            await asyncio.gather(*revive_tasks, return_exceptions=True)
        if sids or active_run_ids:

            async def _mark_tx(session):
                conds = []
                if sids:
                    conds.append(ChatRun.session_id.in_(list(sids)))
                if active_run_ids:
                    conds.append(ChatRun.id.in_(list(active_run_ids)))
                cond = or_(*conds) if len(conds) > 1 else conds[0]
                rows = list(
                    (
                        await session.execute(
                            select(ChatRun)
                            .where(
                                cond,
                                ChatRun.status.in_(ACTIVE_RUN_STATUSES),
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                now = _utcnow()
                for r in rows:
                    r.status = "cancelled"
                    r.finished_at = now
                    r.error = "server_shutdown"
                await session.flush()
                for r in rows:
                    eid = await session.scalar(
                        select(ChatSession.engagement_id).where(
                            ChatSession.id == r.session_id
                        )
                    )
                    await record_event(
                        session,
                        "chat.run_cancelled",
                        engagement_id=eid,
                        session_id=r.session_id,
                        payload={
                            "session_id": r.session_id,
                            "run_id": r.id,
                            "error": "server_shutdown",
                        },
                    )

            with contextlib.suppress(Exception):
                await run_write_tx(self.session_factory, _mark_tx)
        self._session_tasks.clear()
        self._active.clear()


__all__ = ["ChatManager"]
