"""ToolGate: quarantine -> policy -> HITL -> fresh policy recheck -> runtime -> atomic audit."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import dataclasses
import hashlib
import inspect
import json
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from mendicant.api.deps import write_audit
from mendicant.db.models import (
    Artifact,
    ChatSession,
    CustomTool,
    Engagement,
    Intent,
    TrafficInteraction,
    ToolApproval,
    ToolExecution,
    WorkerRuntime,
    WorkerStep,
)
from mendicant.db.tx import run_read_tx, run_write_tx
from mendicant.events.outbox import record_event
from mendicant.evidence.artifacts import save_artifact
from mendicant.llm.types import ToolDispatchResult, ToolInvocation
from mendicant.security.redaction import redact_text
from mendicant.tools.armory_argv import get_armory_spec
from mendicant.tools.quarantine import is_tool_quarantined

_REJECTION_NAMES = {"ToolRejected", "StaleApproval", "ApprovalRejected"}
_BUILTIN_GATE_NAMES = frozenset(
    {"bash", "sandbox__bash", "http_request", "http__request", "read_artifact", "write_artifact"}
)


async def _canonical_gate_tool_name(session_factory: Any, name: str) -> str:
    """Canonicalize armory dash/underscore and custom bare/namespaced aliases before policy/quarantine."""
    if name.startswith("armory__"):
        spec = get_armory_spec(name[len("armory__") :])
        return f"armory__{spec.id}" if spec is not None else name
    if name.startswith(("custom__", "mcp__")) or name in _BUILTIN_GATE_NAMES or session_factory is None:
        return name

    async def _q(s):
        return await s.scalar(
            select(CustomTool.name).where(CustomTool.name == name, CustomTool.enabled.is_(True)).limit(1)
        )

    try:
        found = await run_read_tx(session_factory, _q)
    except Exception:
        found = None
    return f"custom__{name}" if found else name


def _accepts_kwarg(fn: Any, kw: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    return any(p.kind == inspect.Parameter.VAR_KEYWORD or p.name == kw for p in sig.parameters.values())


def _json_safe(value: Any, *, _depth: int = 0) -> Any:
    if _depth > 20:
        return str(value)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return {str(k): _json_safe(v, _depth=_depth + 1) for k, v in value.items() if not str(k).endswith("_bytes")}
    if isinstance(value, (list, tuple, set)):
        return [_json_safe(v, _depth=_depth + 1) for v in value]
    try:
        json.dumps(value)
        return value
    except Exception:
        return str(value)


def _is_approval_rejection(exc: BaseException) -> bool:
    names = {cls.__name__ for cls in type(exc).__mro__}
    if names & _REJECTION_NAMES:
        return True
    for mod_path, attr in (
        ("mendicant.agents.hitl", "ToolRejected"),
        ("mendicant.agents.policy", "StaleApproval"),
        ("mendicant.tools.approvals", "ToolRejected"),
        ("mendicant.tools.approvals", "StaleApproval"),
    ):
        try:
            import importlib

            mod = importlib.import_module(mod_path)
            cls = getattr(mod, attr, None)
            if isinstance(cls, type) and isinstance(exc, cls):
                return True
        except Exception:
            continue
    return False


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def _content_type(headers: dict[str, str]) -> str:
    for k, v in (headers or {}).items():
        if k.lower() == "content-type" and v:
            return v.split(";", 1)[0].strip() or "application/octet-stream"
    return "application/octet-stream"


def _safe_diagnostics(value: Any) -> dict[str, Any]:
    """Allowlist bounded, non-secret execution and scope-denial diagnostics."""
    if not isinstance(value, dict):
        return {}
    out: dict[str, Any] = {}
    for key in (
        "denial_layer", "reason", "host", "executor_type", "image", "image_digest",
        "network_mode", "readiness_reason", "timeout_layer",
    ):
        if value.get(key) is not None:
            out[key] = redact_text(str(value[key]))[:512]
    for key in ("port", "policy_revision", "redirect_hop", "proxy_scope_snapshot_version"):
        if value.get(key) is not None:
            try:
                out[key] = int(value[key])
            except (TypeError, ValueError):
                pass
    block = value.get("last_block")
    if isinstance(block, dict):
        safe_block: dict[str, Any] = {}
        for key in ("code", "reason", "host"):
            if block.get(key) is not None:
                safe_block[key] = redact_text(str(block[key]))[:512]
        if block.get("port") is not None:
            try:
                safe_block["port"] = int(block["port"])
            except (TypeError, ValueError):
                pass
        if block.get("at_unix") is not None and isinstance(block.get("at_unix"), (int, float)):
            safe_block["at_unix"] = float(block["at_unix"])
        out["last_block"] = safe_block
    return out


def _policy_diagnostics(context: Any, reason: str, target: str) -> dict[str, Any]:
    from urllib.parse import urlsplit

    parsed = urlsplit(target if "://" in target else f"//{target}")
    diagnostics: dict[str, Any] = {
        "denial_layer": "policy_gate",
        "reason": redact_text(reason)[:500],
        "host": (parsed.hostname or "")[:255],
        "redirect_hop": 0,
    }
    try:
        diagnostics["port"] = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        pass
    revision = getattr(context, "revision", None)
    if revision is not None:
        diagnostics["policy_revision"] = int(revision)
    return _safe_diagnostics(diagnostics)


def _source_outcome_metadata(metadata: dict[str, Any]) -> dict[str, Any]:
    allowed = (
        "source_tool_execution_id", "source_exit_status", "source_exit_code",
        "source_timed_out", "source_blocked_by_scope",
    )
    out = {key: metadata.get(key) for key in allowed if key in metadata}
    if metadata.get("retrieval_status") is not None:
        out["retrieval_status"] = str(metadata.get("retrieval_status"))[:16]
    return out


def _targets_for(invocation_args: dict, tdef: Any) -> list[str]:
    fields = list(getattr(tdef, "target_fields", None) or []) if tdef else []
    fields += ["url", "target", "host", "ip", "domain", "rhost", "address"]
    out: list[str] = []
    for f in fields:
        v = invocation_args.get(f)
        if isinstance(v, str) and v.strip() and v not in out:
            out.append(v)
        elif isinstance(v, list):
            for item in v:
                if isinstance(item, str) and item and item not in out:
                    out.append(item)
    return out


class ToolGate:
    """Execute one ToolInvocation under quarantine, policy, and HITL governance."""

    def __init__(self, session_factory, *, runtime, policy_gate=None, approval_service=None) -> None:
        self.session_factory = session_factory
        self.runtime = runtime
        self._injected_policy = policy_gate
        self._injected_approvals = approval_service
        self._policy = policy_gate
        self._approvals = approval_service

    def _policy_gate(self):
        if self._policy is None:
            from mendicant.tools.policy_gate import PolicyGate

            self._policy = PolicyGate(self.session_factory)
        return self._policy

    def _approval_service(self):
        if self._approvals is None:
            from mendicant.tools.approvals import get_approval_service

            self._approvals = get_approval_service(self.session_factory)
        return self._approvals

    async def _upsert_worker_runtime(
        self,
        engagement_id: str | None,
        worker_id: str | None,
        status: str,
        intent_id: str | None = None,
        incarnation_id: str | None = None,
    ) -> None:
        if not engagement_id or not worker_id:
            return

        async def _w(session):
            eng = await session.get(Engagement, engagement_id)
            if eng is None:
                return
            current_intent = None
            if intent_id:
                it = await session.get(Intent, intent_id)
                if it is not None:
                    current_intent = intent_id
            now = datetime.now(timezone.utc)
            values = {
                "engagement_id": engagement_id,
                "worker_id": str(worker_id)[:128],
                "status": status,
                "current_intent_id": current_intent,
                "completed_count": 0,
                "last_heartbeat_at": now,
                "updated_at": now,
            }
            if incarnation_id is not None:
                values["incarnation_id"] = incarnation_id
            stmt = sqlite_insert(WorkerRuntime).values(**values)
            stmt = stmt.on_conflict_do_update(
                index_elements=["engagement_id", "worker_id"],
                set_={
                    "status": status,
                    "current_intent_id": current_intent,
                    "last_heartbeat_at": now,
                    "updated_at": now,
                },
                where=(
                    WorkerRuntime.incarnation_id == incarnation_id
                    if incarnation_id is not None
                    else None
                ),
            )
            await session.execute(stmt)

        await run_write_tx(self.session_factory, _w)

    async def _persist_block(
        self,
        *,
        tool_execution_id: str,
        invocation: ToolInvocation,
        args: dict,
        context: Any,
        reason: str,
        blocked_by_scope: bool,
        is_quarantine: bool = False,
        worker_id: str | None = None,
        session_id: str | None = None,
        actor: str = "worker",
        exit_status: str = "blocked",
        diagnostics: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        engagement_id = getattr(context, "engagement_id", None)
        intent_id = getattr(context, "intent_id", None)
        tdef = None
        target_summary = ", ".join(_targets_for(args, tdef))[:512]
        args_json = _json_safe(args)
        args_display = redact_text(
            str(args.get("command")) if args.get("command") else json.dumps(args_json, default=str)
        )[:300]
        safe_diagnostics = _safe_diagnostics(diagnostics) if diagnostics else _policy_diagnostics(context, reason, target_summary)
        orch = getattr(self.runtime, "sandbox_router", None)
        if blocked_by_scope and engagement_id and orch is not None and getattr(orch, "enabled", False):
            try:
                extra = await orch.scope_diagnostics(str(engagement_id))
                if isinstance(extra, dict):
                    safe_diagnostics = _safe_diagnostics({**safe_diagnostics, **extra})
            except Exception:
                pass

        async def _w(session):
            te_intent_id = intent_id if (intent_id and await session.get(Intent, intent_id) is not None) else None
            te_engagement_id = engagement_id if (engagement_id and await session.get(Engagement, engagement_id) is not None) else None
            ws_session_id = session_id if (session_id and await session.get(ChatSession, session_id) is not None) else None
            session.add(
                ToolExecution(
                    id=tool_execution_id,
                    intent_id=te_intent_id,
                    engagement_id=te_engagement_id,
                    tool_name=invocation.name,
                    args=args_json,
                    duration_ms=0.0,
                    exit_status=exit_status,
                    exit_code=None,
                    timed_out=False,
                    blocked_by_scope=bool(blocked_by_scope),
                    diagnostics_json=safe_diagnostics,
                    args_display=args_display,
                    target_summary=redact_text(target_summary)[:512],
                    correlation_id=getattr(context, "correlation_id", None) if len(str(getattr(context, "correlation_id", "") or "")) <= 36 else None,
                )
            )
            await session.flush()
            if te_intent_id or ws_session_id:
                base = await session.scalar(
                    select(func.coalesce(func.max(WorkerStep.step_index), 0)).where(
                        (WorkerStep.intent_id == te_intent_id)
                        if te_intent_id
                        else ((WorkerStep.session_id == ws_session_id) & (WorkerStep.intent_id.is_(None)))
                    )
                )
                session.add(
                    WorkerStep(
                        engagement_id=te_engagement_id,
                        intent_id=te_intent_id,
                        session_id=ws_session_id,
                        step_index=int(base or 0) + 1,
                        kind="tool_result",
                        tool_name=invocation.name,
                        summary=redact_text(f"{exit_status.title()}: {reason}")[:500],
                        args_digest=hashlib.sha256(json.dumps(args_json, sort_keys=True, default=str).encode()).hexdigest(),
                        worker_id=worker_id,
                        metadata_json={
                            "tool_execution_id": tool_execution_id,
                            "exit_status": exit_status,
                            "exit_code": None,
                            "timed_out": False,
                            "blocked_by_scope": bool(blocked_by_scope),
                            "diagnostics": safe_diagnostics,
                        },
                    )
                )
            kind = "tool.scope_blocked" if blocked_by_scope else "tool.finished"
            await record_event(
                session,
                kind,
                engagement_id=engagement_id,
                session_id=session_id,
                actor=actor,
                payload={
                    "tool_execution_id": tool_execution_id,
                    "tool_name": invocation.name,
                    "target": redact_text(target_summary)[:512],
                    "reason": reason,
                    "exit_status": exit_status,
                    "exit_code": None,
                    "timed_out": False,
                    "blocked_by_scope": bool(blocked_by_scope),
                    "diagnostics": safe_diagnostics,
                    "intent_id": intent_id,
                },
            )
            if is_quarantine or blocked_by_scope:
                await write_audit(
                    session,
                    action="tool.quarantined_blocked" if is_quarantine else "tool.scope_blocked",
                    actor=actor,
                    target_type="tool_execution",
                    target_id=tool_execution_id,
                    diff={
                        "tool_name": invocation.name,
                        "reason": reason,
                        "blocked_by_scope": bool(blocked_by_scope),
                        "diagnostics": safe_diagnostics,
                    },
                )

        await run_write_tx(self.session_factory, _w)
        return safe_diagnostics

    async def invoke(
        self,
        invocation: ToolInvocation,
        *,
        context: Any,
        worker_id: str | None = None,
        incarnation_id: str | None = None,
        session_id: str | None = None,
        cancel_event: asyncio.Event | None = None,
        actor: str = "worker",
        event_callback=None,
    ) -> ToolDispatchResult:
        """Evaluate and run a tool call. event_callback receives only approval events."""
        tool_execution_id = str(uuid.uuid4())
        intent_id = getattr(context, "intent_id", None)
        engagement_id = getattr(context, "engagement_id", None)
        args = dict(invocation.arguments or {})
        # F-05: bind the chat session onto the policy context so session-scoped
        # trusted rules (and approvals) apply only to this session. Callers
        # build a fresh context per invoke, so mutating it here is safe; the
        # suppress guard keeps non-PolicyContext callers working.
        if session_id and not getattr(context, "session_id", None):
            with contextlib.suppress(AttributeError, TypeError):
                context.session_id = str(session_id)
        if invocation.parse_error:
            return ToolDispatchResult(content=f"Invalid JSON arguments: {invocation.parse_error}", is_error=True)

        canonical_name = await _canonical_gate_tool_name(self.session_factory, invocation.name)
        if canonical_name != invocation.name:
            invocation = dataclasses.replace(invocation, name=canonical_name)
        try:
            tdef = await self.runtime.get_tool_def(
                invocation.name,
                engagement_id=engagement_id,
                apply_readiness=True,
            )
        except Exception:
            tdef = None

        block_unreviewed = bool(getattr(context, "block_unreviewed_skills", False))
        if await is_tool_quarantined(self.session_factory, invocation.name, block_unreviewed=block_unreviewed):
            await self._persist_block(
                tool_execution_id=tool_execution_id,
                invocation=invocation,
                args=args,
                context=context,
                reason="skill_quarantined",
                blocked_by_scope=False,
                is_quarantine=True,
                worker_id=worker_id,
                session_id=session_id,
                actor=actor,
            )
            return ToolDispatchResult(
                content="Blocked: tool is quarantined by skill governance policy.",
                is_error=True,
                metadata={"quarantined": True},
            )

        decision = await _maybe_await(
            self._policy_gate().evaluate(
                tool_name=invocation.name,
                args=args,
                safety_class=getattr(tdef, "safety_class", None) if tdef else None,
                category=getattr(tdef, "category", "custom") if tdef else "custom",
                context=context,
                low_impact=getattr(tdef, "low_impact", True) if tdef else True,
                target_fields=getattr(tdef, "target_fields", None) if tdef else None,
            )
        )
        if not decision.allowed or decision.requires_approval is False and getattr(decision, "status", "") == "blocked":
            await self._persist_block(
                tool_execution_id=tool_execution_id,
                invocation=invocation,
                args=args,
                context=context,
                reason=str(getattr(decision, "reason", "policy_blocked")),
                blocked_by_scope=bool(getattr(decision, "blocked_by_scope", False)),
                worker_id=worker_id,
                session_id=session_id,
                actor=actor,
            )
            return ToolDispatchResult(
                content=f"Blocked by policy: {getattr(decision, 'reason', 'policy_blocked')}",
                is_error=True,
                metadata={"blocked_by_scope": bool(getattr(decision, "blocked_by_scope", False))},
            )
        if getattr(decision, "blocked_by_scope", False):
            await self._persist_block(
                tool_execution_id=tool_execution_id,
                invocation=invocation,
                args=args,
                context=context,
                reason=str(getattr(decision, "reason", "out_of_scope")),
                blocked_by_scope=True,
                worker_id=worker_id,
                session_id=session_id,
                actor=actor,
            )
            return ToolDispatchResult(
                content=f"Blocked by policy: {getattr(decision, 'reason', 'out_of_scope')}",
                is_error=True,
                metadata={"blocked_by_scope": True},
            )

        final_args = args
        approval_id: str | None = None
        if decision.requires_approval:
            svc = self._approval_service()
            row = await _maybe_await(
                svc.request_approval(
                    engagement_id=engagement_id,
                    intent_id=intent_id,
                    tool_name=invocation.name,
                    args=args,
                    safety_class=getattr(decision, "safety_class", None),
                    policy_revision=getattr(context, "revision", None),
                    summary_of_risk=None,
                    # F-05: carry the session so approve() can scope session_*
                    # trusted rules to this chat session.
                    session_id=session_id or getattr(context, "session_id", None),
                )
            )
            approval_id = row.id
            await self._upsert_worker_runtime(
                engagement_id, worker_id, "awaiting_approval", intent_id, incarnation_id
            )
            if event_callback is not None:
                await _maybe_await(
                    event_callback(
                        {"type": "approval_requested", "approval_id": row.id, "tool_name": invocation.name}
                    )
                )
            try:
                approved_row = await svc.wait_for_decision(row.id, cancel_event=cancel_event)
            except Exception as exc:
                if not _is_approval_rejection(exc):
                    raise
                reason = redact_text(str(exc))
                rejection_diagnostics = _policy_diagnostics(context, reason, "")
                async def _reject_tx(session):
                    rej_intent = intent_id if (intent_id and await session.get(Intent, intent_id) is not None) else None
                    rej_session = session_id if (session_id and await session.get(ChatSession, session_id) is not None) else None
                    rej_eng = engagement_id if (engagement_id and await session.get(Engagement, engagement_id) is not None) else None
                    rej_approval = row.id if await session.get(ToolApproval, row.id) is not None else None
                    session.add(
                        ToolExecution(
                            id=tool_execution_id,
                            intent_id=rej_intent,
                            engagement_id=rej_eng,
                            approval_id=rej_approval,
                            tool_name=invocation.name,
                            args=_json_safe(args),
                            duration_ms=0.0,
                            exit_status="rejected",
                            exit_code=None,
                            timed_out=False,
                            blocked_by_scope=False,
                            diagnostics_json=rejection_diagnostics,
                            args_display=redact_text(json.dumps(_json_safe(args), default=str))[:300],
                        )
                    )
                    await session.flush()
                    if rej_intent or rej_session:
                        base = await session.scalar(
                            select(func.coalesce(func.max(WorkerStep.step_index), 0)).where(
                                (WorkerStep.intent_id == rej_intent)
                                if rej_intent
                                else ((WorkerStep.session_id == rej_session) & (WorkerStep.intent_id.is_(None)))
                            )
                        )
                        session.add(
                            WorkerStep(
                                engagement_id=rej_eng,
                                intent_id=rej_intent,
                                session_id=rej_session,
                                step_index=int(base or 0) + 1,
                                kind="system",
                                summary=f"Tool not executed: approval not granted ({reason[:200]})",
                                worker_id=worker_id,
                                metadata_json={
                                    "tool_execution_id": tool_execution_id,
                                    "exit_status": "rejected",
                                    "exit_code": None,
                                    "timed_out": False,
                                    "diagnostics": rejection_diagnostics,
                                },
                            )
                        )
                    await record_event(
                        session,
                        "tool.finished",
                        engagement_id=engagement_id,
                        session_id=session_id,
                        actor=actor,
                        payload={
                            "tool_execution_id": tool_execution_id,
                            "tool_name": invocation.name,
                            "exit_status": "rejected",
                            "exit_code": None,
                            "timed_out": False,
                            "diagnostics": rejection_diagnostics,
                            "reason": reason[:300],
                        },
                    )

                await run_write_tx(self.session_factory, _reject_tx)
                await self._upsert_worker_runtime(
                    engagement_id, worker_id, "idle", incarnation_id=incarnation_id
                )
                return ToolDispatchResult(
                    content=f"Tool call rejected or invalidated before execution: {reason}",
                    is_error=True,
                    metadata={
                        "approval_rejected": True,
                        "tool_execution_id": tool_execution_id,
                        "exit_status": "rejected",
                        "exit_code": None,
                        "timed_out": False,
                        "diagnostics": rejection_diagnostics,
                    },
                )
            final_args = dict(approved_row.args or invocation.arguments)
            if event_callback is not None:
                await _maybe_await(
                    event_callback(
                        {"type": "approval_resolved", "approval_id": row.id, "status": getattr(approved_row, "status", "approved")}
                    )
                )
            # Re-read fresh policy revision/stop state and re-evaluate final args.
            async def _fresh_eng(session):
                return await session.get(Engagement, engagement_id) if engagement_id else None

            eng_row = await run_read_tx(self.session_factory, _fresh_eng)
            db_rev = getattr(eng_row, "policy_revision", None) if eng_row is not None else getattr(context, "revision", None)
            db_stopped = bool(getattr(eng_row, "policy_stopped", False)) if eng_row is not None else False
            approved_rev = getattr(approved_row, "policy_revision", None)
            if db_rev is not None and approved_rev is not None and db_rev != approved_rev:
                with contextlib.suppress(Exception):
                    reject_fn = getattr(svc, "reject", None)
                    if reject_fn is not None:
                        await _maybe_await(reject_fn(row.id, reason="policy_revision_changed"))
                await self._persist_block(
                    tool_execution_id=tool_execution_id,
                    invocation=invocation,
                    args=final_args,
                    context=context,
                    reason="policy_revision_changed",
                    blocked_by_scope=False,
                    worker_id=worker_id,
                    session_id=session_id,
                    actor=actor,
                    exit_status="rejected",
                )
                return ToolDispatchResult(
                    content="Policy changed since approval; new approval required.",
                    is_error=True,
                    metadata={"approval_stale": True, "exit_status": "rejected", "tool_execution_id": tool_execution_id},
                )
            fresh_ctx = copy.copy(context)
            try:
                fresh_ctx.revision = db_rev if db_rev is not None else getattr(context, "revision", 1)
                fresh_ctx.emergency_stop = bool(getattr(context, "emergency_stop", False) or db_stopped)
            except Exception:
                fresh_ctx = SimpleNamespace(
                    engagement_id=engagement_id,
                    scope=getattr(context, "scope", None),
                    mode=getattr(context, "mode", "guided"),
                    revision=db_rev or 1,
                    emergency_stop=db_stopped,
                )
            fresh_decision = await _maybe_await(
                self._policy_gate().evaluate(
                    tool_name=invocation.name,
                    args=final_args,
                    safety_class=getattr(tdef, "safety_class", None) if tdef else None,
                    category=getattr(tdef, "category", "custom") if tdef else "custom",
                    context=fresh_ctx,
                    low_impact=getattr(tdef, "low_impact", True) if tdef else True,
                    target_fields=getattr(tdef, "target_fields", None) if tdef else None,
                )
            )
            # Operator just approved this tool/category under unchanged policy revision;
            # re-check hard safety boundaries (scope, window, emergency stop) on final args,
            # never re-demand approval for the same still-approval-required rule.
            if not fresh_decision.allowed:
                reason = str(getattr(fresh_decision, "reason", "policy_changed_after_approval"))
                await self._persist_block(
                    tool_execution_id=tool_execution_id,
                    invocation=invocation,
                    args=final_args,
                    context=fresh_ctx,
                    reason=reason,
                    blocked_by_scope=bool(getattr(fresh_decision, "blocked_by_scope", False)),
                    worker_id=worker_id,
                    session_id=session_id,
                    actor=actor,
                )
                return ToolDispatchResult(
                    content=f"Blocked by policy after approval: {reason}",
                    is_error=True,
                    metadata={"blocked_by_scope": bool(getattr(fresh_decision, "blocked_by_scope", False))},
                )

        scope = getattr(context, "scope", None)
        scope_check = None
        if scope is not None and hasattr(scope, "allows"):
            scope_check = lambda target: scope.allows(target)  # noqa: E731
        timeout_arg = final_args.get("timeout_s")
        timeout_s = float(timeout_arg) if isinstance(timeout_arg, (int, float)) and not isinstance(timeout_arg, bool) else None

        if cancel_event is not None and cancel_event.is_set():
            await self._persist_block(
                tool_execution_id=tool_execution_id,
                invocation=invocation,
                args=final_args,
                context=context,
                reason="cancelled_before_execution",
                blocked_by_scope=False,
                worker_id=worker_id,
                session_id=session_id,
                actor=actor,
                exit_status="interrupted",
            )
            return ToolDispatchResult(
                content="Tool execution cancelled before start",
                is_error=True,
                metadata={
                    "interrupted": True,
                    "exit_status": "interrupted",
                    "exit_code": None,
                    "timed_out": False,
                    "tool_execution_id": tool_execution_id,
                },
            )

        try:
            exec_kw: dict[str, Any] = {
                "name": invocation.name,
                "args": final_args,
                "engagement_id": engagement_id,
                "intent_id": intent_id,
                "tool_execution_id": tool_execution_id,
                "timeout_s": timeout_s,
                "scope_check": scope_check,
            }
            if cancel_event is not None and _accepts_kwarg(self.runtime.execute, "cancel_event"):
                exec_kw["cancel_event"] = cancel_event
            result = await self.runtime.execute(**exec_kw)
        except asyncio.CancelledError:
            async def _cancel_tx(session):
                c_intent = intent_id if (intent_id and await session.get(Intent, intent_id) is not None) else None
                c_eng = engagement_id if (engagement_id and await session.get(Engagement, engagement_id) is not None) else None
                session.add(
                    ToolExecution(
                        id=tool_execution_id,
                        intent_id=c_intent,
                        engagement_id=c_eng,
                        tool_name=invocation.name,
                        args=_json_safe(final_args),
                        duration_ms=0.0,
                        exit_status="interrupted",
                        exit_code=None,
                        timed_out=False,
                        blocked_by_scope=False,
                        diagnostics_json={"reason": "cancelled_during_execution"},
                    )
                )
                await session.flush()
            ptask = asyncio.create_task(run_write_tx(self.session_factory, _cancel_tx))
            try:
                await asyncio.shield(ptask)
            except Exception:
                pass
            raise
        except Exception as exc:
            from mendicant.tools.defs import ToolExecResult

            result = ToolExecResult(
                output=f"Tool execution exception: {redact_text(str(exc))}",
                exit_code=1,
                exit_status="error",
            )

        exit_status = str(getattr(result, "exit_status", "success") or "success")
        if getattr(result, "timed_out", False):
            exit_status = "timeout"
        elif exit_status not in ("success", "error", "timeout", "blocked", "rejected", "interrupted"):
            exit_status = "success" if getattr(result, "exit_code", 0) == 0 else "error"
        metadata = getattr(result, "metadata", {}) or {}
        blocked_by_scope = bool(exit_status == "blocked" and metadata.get("scope_blocked", True))
        diagnostics = _safe_diagnostics(metadata.get("diagnostics") or metadata)
        source_outcome = _source_outcome_metadata(metadata) if invocation.name == "read_artifact" else {}
        retrieval_status = str(metadata.get("retrieval_status") or "")[:16] if invocation.name == "read_artifact" else None
        source_tool_execution_id = (
            str(metadata.get("source_tool_execution_id") or "")[:36] or None
            if invocation.name == "read_artifact"
            else None
        )
        duration_ms = float(getattr(result, "duration_ms", 0.0) or 0.0)
        raw_output = getattr(result, "raw_output", b"") or (getattr(result, "output", "") or "").encode("utf-8")
        output_text = str(getattr(result, "output", "") or "")
        safe_args = _json_safe(final_args)
        args_json_for_hash = json.dumps(safe_args, sort_keys=True, default=str)
        args_digest = hashlib.sha256(args_json_for_hash.encode()).hexdigest()
        args_display = redact_text(
            str(final_args.get("command")) if final_args.get("command") else json.dumps(safe_args, default=str)
        )[:300]
        targets = _targets_for(final_args, tdef)
        target_summary = redact_text(", ".join(targets))[:512]

        async def _complete_tx(session):
            nonlocal source_tool_execution_id, source_outcome
            te_intent_id = intent_id if (intent_id and await session.get(Intent, intent_id) is not None) else None
            te_engagement_id = engagement_id if (engagement_id and await session.get(Engagement, engagement_id) is not None) else None
            ws_session_id = session_id if (session_id and await session.get(ChatSession, session_id) is not None) else None
            traffic_ids: list[str] = []
            # Sandbox builtin HTTP is already captured by its task listener.
            # Keep proxy attribution instead of inserting a duplicate tool-linked row.
            traffic_items = [] if metadata.get("traffic_recorded_by_proxy") else (metadata.get("traffic") or [])
            hosts: list[str] = []
            safe_tool = "".join(ch if ch.isalnum() or ch in "_.-" else "_" for ch in invocation.name)[:80]
            art = None
            if invocation.name == "read_artifact":
                requested_artifact_id = str(final_args.get("artifact_id") or "")
                reuse_id = str(metadata.get("reuse_artifact_id") or "")
                if reuse_id and reuse_id == requested_artifact_id:
                    candidate = await session.get(Artifact, reuse_id)
                    if candidate is not None and candidate.engagement_id == te_engagement_id:
                        art = candidate
                if source_tool_execution_id:
                    source_row = await session.get(ToolExecution, source_tool_execution_id)
                    if (
                        source_row is None
                        or source_row.id == tool_execution_id
                        or source_row.tool_name == "read_artifact"
                        or source_row.artifact_id != requested_artifact_id
                    ):
                        source_tool_execution_id = None
                        source_outcome = {}
            if art is None:
                art = await save_artifact(
                    session,
                    raw_output,
                    engagement_id=te_engagement_id,
                    kind="tool_output",
                    filename=f"{safe_tool}.txt",
                    mime_type="text/plain",
                    artifact_root=self.runtime.artifact_root,
                )
            approval_fk = approval_id if (approval_id and await session.get(ToolApproval, approval_id) is not None) else None
            session.add(
                ToolExecution(
                    id=tool_execution_id,
                    intent_id=te_intent_id,
                    engagement_id=te_engagement_id,
                    tool_name=invocation.name,
                    args=safe_args,
                    duration_ms=duration_ms,
                    exit_status=exit_status,
                    exit_code=getattr(result, "exit_code", None),
                    timed_out=bool(getattr(result, "timed_out", False) or exit_status == "timeout"),
                    blocked_by_scope=bool(blocked_by_scope),
                    diagnostics_json=diagnostics,
                    retrieval_status=retrieval_status or None,
                    source_tool_execution_id=source_tool_execution_id,
                    artifact_id=art.id,
                    approval_id=approval_fk,
                    args_display=args_display,
                    target_summary=target_summary,
                    correlation_id=getattr(context, "correlation_id", None) if len(str(getattr(context, "correlation_id", "") or "")) <= 36 else None,
                )
            )
            await session.flush()
            if isinstance(traffic_items, list):
                for item in traffic_items:
                    if not isinstance(item, dict):
                        continue
                    t = dict(item)
                    req_bytes = t.pop("req_body_bytes", b"") or b""
                    res_bytes = t.pop("res_body_bytes", b"") or b""
                    req_art_id = None
                    res_art_id = None
                    if req_bytes:
                        req_art = await save_artifact(
                            session,
                            bytes(req_bytes) if isinstance(req_bytes, (bytes, bytearray)) else str(req_bytes).encode(),
                            engagement_id=te_engagement_id,
                            kind="http_req_body",
                            filename="request.body",
                            mime_type=_content_type(t.get("req_headers") or {}),
                            artifact_root=self.runtime.artifact_root,
                        )
                        req_art_id = req_art.id
                    if res_bytes:
                        res_art = await save_artifact(
                            session,
                            bytes(res_bytes) if isinstance(res_bytes, (bytes, bytearray)) else str(res_bytes).encode(),
                            engagement_id=te_engagement_id,
                            kind="http_res_body",
                            filename="response.body",
                            mime_type=_content_type(t.get("res_headers") or {}),
                            artifact_root=self.runtime.artifact_root,
                        )
                        res_art_id = res_art.id
                    scheme = str(t.get("scheme") or "http")
                    port_val = t.get("port")
                    try:
                        port_int = int(port_val) if port_val is not None else (443 if scheme == "https" else 80)
                    except (TypeError, ValueError):
                        port_int = 443 if scheme == "https" else 80
                    status_val = t.get("status_code")
                    req_h = {str(k): str(v) for k, v in dict(t.get("req_headers") or {}).items()}
                    res_h = {str(k): str(v) for k, v in dict(t.get("res_headers") or {}).items()}
                    host_s = str(t.get("host") or "")
                    hosts.append(host_s)
                    ti = TrafficInteraction(
                        engagement_id=te_engagement_id,
                        tool_execution_id=tool_execution_id,
                        proxy_task_tag=te_engagement_id,
                        method=str(t.get("method") or "GET")[:32],
                        scheme=scheme[:16],
                        host=host_s[:255],
                        port=port_int,
                        path=str(t.get("path") or "/"),
                        status_code=int(status_val) if status_val is not None else None,
                        req_headers=req_h,
                        res_headers=res_h,
                        req_body_artifact_id=req_art_id,
                        res_body_artifact_id=res_art_id,
                        req_truncated=bool(t.get("req_truncated", False)),
                        res_truncated=bool(t.get("res_truncated", False)),
                        duration_ms=float(t.get("duration_ms") or 0.0),
                    )
                    session.add(ti)
                    await session.flush()
                    traffic_ids.append(str(ti.id))
            if traffic_ids:
                await record_event(
                    session,
                    "traffic.recorded",
                    engagement_id=te_engagement_id,
                    session_id=session_id,
                    actor=actor,
                    payload={
                        "batch_count": len(traffic_ids),
                        "task_id": engagement_id,
                        "sample_ids": [int(x) for x in traffic_ids[:5]],
                        "top_hosts": sorted(set(h for h in hosts if h))[:5],
                        "tool_execution_id": tool_execution_id,
                    },
                )
            if te_intent_id or ws_session_id:
                base = await session.scalar(
                    select(func.coalesce(func.max(WorkerStep.step_index), 0)).where(
                        (WorkerStep.intent_id == te_intent_id)
                        if te_intent_id
                        else ((WorkerStep.session_id == ws_session_id) & (WorkerStep.intent_id.is_(None)))
                    )
                )
                next_idx = int(base or 0)
                session.add(
                    WorkerStep(
                        engagement_id=te_engagement_id,
                        intent_id=intent_id,
                        session_id=session_id,
                        step_index=next_idx + 1,
                        kind="tool_call",
                        tool_name=invocation.name,
                        summary=args_display,
                        args_digest=args_digest,
                        worker_id=worker_id,
                        metadata_json={"tool_execution_id": tool_execution_id},
                    )
                )
                session.add(
                    WorkerStep(
                        engagement_id=te_engagement_id,
                        intent_id=intent_id,
                        session_id=session_id,
                        step_index=next_idx + 2,
                        kind="tool_result",
                        tool_name=invocation.name,
                        summary=redact_text(output_text[:500]),
                        artifact_id=art.id,
                        duration_ms=duration_ms,
                        worker_id=worker_id,
                        metadata_json={
                            "exit_status": exit_status,
                            "exit_code": getattr(result, "exit_code", None),
                            "timed_out": bool(getattr(result, "timed_out", False) or exit_status == "timeout"),
                            "blocked_by_scope": bool(blocked_by_scope),
                            "diagnostics": diagnostics,
                            "tool_execution_id": tool_execution_id,
                            **source_outcome,
                        },
                    )
                )
            await record_event(
                session,
                "tool.finished",
                engagement_id=te_engagement_id,
                session_id=session_id,
                actor=actor,
                payload={
                    "tool_execution_id": tool_execution_id,
                    "tool_name": invocation.name,
                    "exit_status": exit_status,
                    "exit_code": getattr(result, "exit_code", None),
                    "timed_out": bool(getattr(result, "timed_out", False) or exit_status == "timeout"),
                    "duration_ms": duration_ms,
                    "blocked_by_scope": bool(blocked_by_scope),
                    "diagnostics": diagnostics,
                    **source_outcome,
                    "artifact_id": art.id,
                    "summary": redact_text(output_text[:300]),
                    "intent_id": intent_id,
                    "traffic_ids": traffic_ids,
                },
            )
            return art.id, traffic_ids

        artifact_id, traffic_ids = await run_write_tx(self.session_factory, _complete_tx)
        await self._upsert_worker_runtime(
            engagement_id, worker_id, "idle", intent_id, incarnation_id
        )
        if len(output_text) > 24000:
            model_preview = output_text[:12000] + f"\n...[middle omitted; full output artifact_id={artifact_id}]...\n" + output_text[-12000:]
        else:
            model_preview = output_text
        return ToolDispatchResult(
            content=model_preview,
            is_error=exit_status not in ("success",),
            artifact_id=artifact_id,
            metadata={
                "tool_execution_id": tool_execution_id,
                "exit_code": getattr(result, "exit_code", None),
                "exit_status": exit_status,
                "timed_out": bool(getattr(result, "timed_out", False) or exit_status == "timeout"),
                "traffic_ids": traffic_ids,
                "blocked_by_scope": blocked_by_scope,
                "diagnostics": diagnostics,
                **source_outcome,
            },
        )


__all__ = ["ToolGate"]
