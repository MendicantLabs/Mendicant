"""Operator steering card classification and atomic confirmation engine."""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import re
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from mendicant.api.deps import write_audit
from mendicant.api.errors import APIError
from mendicant.db.models import (
    AppSetting,
    ChatMessage,
    ChatRun,
    ChatSession,
    Engagement,
    Goal,
    SteeringAction,
)
from mendicant.db.tx import run_read_tx, run_write_tx
from mendicant.engine.scope_ops import (
    apply_scope_change_in_session,
    validate_scope_payload,
)
from mendicant.events.outbox import record_event
from mendicant.security.redaction import redact_data

logger = logging.getLogger("mendicant.engine.steering")

_CIDR_IP_RE = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}(?:/\d{1,2})?\b")
_DOMAIN_RE = re.compile(
    r"(?<![@\w.-])(?:[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\.)+[a-zA-Z]{2,63}(?![\w.-])"
)
_DENY_PATTERNS = [
    r"\bdeny\b",
    r"\bdenied\b",
    r"\bblock\b",
    r"\bblocked\b",
    r"\bexclude\b",
    r"out[- ]of[- ]scope",
    r"\bnever touch\b",
    r"\bdo not test\b",
    r"do not allow",
    r"never allow",
    r"remove from scope",
]
_ALLOW_PATTERNS = [
    r"\ballow\b",
    r"include in scope",
    r"add to scope",
    r"\bwhitelist\b",
    r"\bin scope\b",
    r"\badd\b.{0,30}\bscope\b",
    r"\binclude\b",
]
_GOAL_RE = re.compile(r"(\badd goal\b|\bnew goal\b|\bgoal\s*:)", re.IGNORECASE)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _dedup(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _extract_targets(content: str) -> tuple[list[str], list[str], list[str]]:
    """Return (allow_networks_with_prefix, denied_ip_or_cidr, domains)."""
    allow_nets: list[str] = []
    deny_targets: list[str] = []
    for tok in _CIDR_IP_RE.findall(content or ""):
        try:
            if "/" in tok:
                net = ipaddress.ip_network(tok, strict=False)
                if net.prefixlen == 0:
                    continue
                allow_nets.append(str(net))
                deny_targets.append(str(net))
            else:
                ip = ipaddress.ip_address(tok)
                allow_nets.append(f"{ip}/32")
                deny_targets.append(str(ip))
        except ValueError:
            continue
    domains = _dedup(
        [m.group(0).lower().rstrip(".") for m in _DOMAIN_RE.finditer(content or "")]
    )
    return _dedup(allow_nets), _dedup(deny_targets), domains


def _merge_scope(
    base: dict[str, Any],
    allowed_networks: list[str],
    allowed_domains: list[str],
    denied_targets: list[str],
) -> dict[str, Any]:
    base_nets = [str(x) for x in (base.get("allowed_networks") or [])]
    base_doms = [str(x) for x in (base.get("allowed_domains") or [])]
    base_deny = [str(x) for x in (base.get("denied_targets") or [])]
    return {
        "allowed_networks": _dedup(base_nets + list(allowed_networks)),
        "allowed_domains": _dedup(base_doms + list(allowed_domains)),
        "denied_targets": _dedup(base_deny + list(denied_targets)),
        "allowed_ports": base.get("allowed_ports"),
        "starts_at": base.get("starts_at"),
        "ends_at": base.get("ends_at"),
    }


class SteeringEngine:
    """Creates deterministic steering cards and applies confirmed effects atomically."""

    def __init__(self, session_factory, *, chat_manager=None) -> None:
        self.session_factory = session_factory
        self.chat_manager = chat_manager

    @staticmethod
    def classify(content: str, *, has_engagement: bool = False) -> dict:
        text = str(content or "").strip()
        lower = text.lower()
        allow_nets, deny_targets, domains = _extract_targets(text)
        is_deny = any(re.search(p, lower) for p in _DENY_PATTERNS)
        is_allow = any(re.search(p, lower) for p in _ALLOW_PATTERNS)

        if (is_deny or is_allow) and (allow_nets or domains):
            if is_deny:
                denied_all = _dedup(deny_targets + domains)
                return {
                    "kind": "scope_change",
                    "action": "deny",
                    "networks": deny_targets,
                    "domains": domains,
                    "scope_patch": {"denied_targets": denied_all},
                    "summary": f"Deny {len(denied_all)} target(s) from scope",
                }
            return {
                "kind": "scope_change",
                "action": "allow",
                "networks": allow_nets,
                "domains": domains,
                "scope_patch": {
                    "allowed_networks": allow_nets,
                    "allowed_domains": domains,
                },
                "summary": f"Allow {len(allow_nets) + len(domains)} target(s) in scope",
            }

        if _GOAL_RE.search(text) and has_engagement:
            clean = re.sub(
                r"^\s*(?:add goal|new goal)\s*[:, -]?\s*",
                "",
                text,
                flags=re.IGNORECASE,
            )
            clean = re.sub(r"^\s*goal\s*:\s*", "", clean, flags=re.IGNORECASE)
            title = (clean or text)[:200]
            return {
                "kind": "goal_add",
                "title": title,
                "description": text[:2000],
                "completion_criteria": [(clean or text)[:300]],
                "summary": f"Add goal: {title[:120]}",
            }

        return {
            "kind": "hint",
            "text": content[:20000],
            "summary": "Operator guidance for session",
        }

    async def confirm(
        self,
        session_id: str,
        *,
        action_id: str,
        approve: bool = True,
        decided_by: str = "operator",
    ) -> dict:
        async def _pre_read(session):
            sess = await session.get(ChatSession, session_id)
            row = await session.get(SteeringAction, action_id)
            if sess is None:
                raise APIError(404, "chat_session_not_found", "Chat session not found")
            if row is None or row.session_id != session_id:
                raise APIError(
                    404, "steering_action_not_found", "Steering action not found"
                )
            if row.status != "pending":
                raise APIError(
                    409,
                    "steering_action_already_decided",
                    "Steering action has already been decided",
                    {"current_status": row.status},
                )
            return dict(row.action_json or {}), sess.engagement_id

        action, engagement_id = await run_read_tx(self.session_factory, _pre_read)
        kind = str(action.get("kind") or "hint")

        if not approve:
            now = _utcnow()
            summary = "Cancelled by operator"

            async def _cancel_tx(session):
                res = await session.execute(
                    update(SteeringAction)
                    .where(
                        SteeringAction.id == action_id,
                        SteeringAction.session_id == session_id,
                        SteeringAction.status == "pending",
                    )
                    .values(
                        status="cancelled",
                        decided_at=now,
                        result_summary=summary,
                    )
                )
                if int(res.rowcount or 0) != 1:
                    cur = await session.scalar(
                        select(SteeringAction.status).where(
                            SteeringAction.id == action_id
                        )
                    )
                    raise APIError(
                        409,
                        "steering_action_already_decided",
                        "Steering action has already been decided",
                        {"current_status": cur or "unknown"},
                    )
                await write_audit(
                    session,
                    action="steering.cancelled",
                    actor=decided_by,
                    target_type="steering_action",
                    target_id=action_id,
                    diff={"session_id": session_id},
                )
                return summary

            summary_out = await run_write_tx(self.session_factory, _cancel_tx)
            return {
                "action_id": action_id,
                "status": "cancelled",
                "result_summary": summary_out,
            }

        if kind == "goal_add" and not engagement_id:
            raise APIError(
                400,
                "goal_requires_engagement",
                "goal_add steering requires a task-bound chat session",
            )
        if kind not in ("scope_change", "goal_add", "hint"):
            raise APIError(400, "invalid_steering_action", f"Unsupported kind: {kind}")

        now = _utcnow()
        base_summary = str(action.get("summary") or "Applied steering action")[:500]
        post_state: dict[str, Any] = {}

        async def _apply_tx(session: AsyncSession) -> dict[str, Any]:
            res = await session.execute(
                update(SteeringAction)
                .where(
                    SteeringAction.id == action_id,
                    SteeringAction.session_id == session_id,
                    SteeringAction.status == "pending",
                )
                .values(
                    status="applied",
                    decided_at=now,
                    result_summary=base_summary,
                )
            )
            if int(res.rowcount or 0) != 1:
                cur = await session.scalar(
                    select(SteeringAction.status).where(SteeringAction.id == action_id)
                )
                raise APIError(
                    409,
                    "steering_action_already_decided",
                    "Steering action has already been decided",
                    {"current_status": cur or "unknown"},
                )

            out: dict[str, Any] = {
                "action_id": action_id,
                "status": "applied",
            }
            summary = base_summary

            if kind == "scope_change":
                patch = action.get("scope_patch") or {}
                if not isinstance(patch, dict):
                    raise APIError(400, "invalid_scope", "scope_patch must be an object")
                add_nets = [str(x) for x in (patch.get("allowed_networks") or [])]
                add_doms = [str(x) for x in (patch.get("allowed_domains") or [])]
                add_deny = [
                    str(x) for x in (patch.get("denied_targets") or [])
                ] + [str(x) for x in (patch.get("denied_networks") or [])]

                if engagement_id is not None:
                    eng = await session.get(Engagement, engagement_id)
                    if eng is None:
                        raise APIError(404, "task_not_found", "Task not found")
                    merged = _merge_scope(
                        dict(eng.scope_json or {}), add_nets, add_doms, add_deny
                    )
                    validated = validate_scope_payload(merged).to_dict()
                    sc_res = await apply_scope_change_in_session(
                        session,
                        engagement_id=engagement_id,
                        new_scope_dict=validated,
                        actor=decided_by,
                    )
                    summary = (
                        f"Applied scope change (policy_revision={sc_res['policy_revision']}, "
                        f"invalidated_approvals={sc_res['invalidated_approvals']})"
                    )
                    out["policy_revision"] = sc_res["policy_revision"]
                    out["invalidated_approvals"] = sc_res["invalidated_approvals"]
                    out["state_version"] = sc_res["state_version"]
                    post_state["wake_engagement"] = engagement_id
                else:
                    key = f"chat_scope:{session_id}"
                    setting = await session.get(AppSetting, key)
                    base_scope = (
                        dict(setting.value_json.get("v") or {})
                        if setting is not None
                        and isinstance(setting.value_json, dict)
                        else {}
                    )
                    merged = _merge_scope(base_scope, add_nets, add_doms, add_deny)
                    normalized = validate_scope_payload(merged).to_dict()
                    upsert = (
                        sqlite_insert(AppSetting)
                        .values(
                            key=key,
                            value_json={"v": normalized},
                            is_secret=False,
                            updated_at=now,
                        )
                        .on_conflict_do_update(
                            index_elements=["key"],
                            set_={
                                "value_json": {"v": normalized},
                                "updated_at": now,
                            },
                        )
                    )
                    await session.execute(upsert)
                    post_state["standalone_scope"] = normalized
                    summary = "Applied standalone chat scope change"
            elif kind == "goal_add":
                criteria = action.get("completion_criteria")
                if not isinstance(criteria, (list, dict)) or criteria is None:
                    criteria = [str(action.get("title") or "")[:300]]
                max_pos = await session.scalar(
                    select(func.coalesce(func.max(Goal.position), 0)).where(
                        Goal.engagement_id == engagement_id
                    )
                )
                goal = Goal(
                    id=str(uuid.uuid4()),
                    engagement_id=engagement_id,
                    parent_id=None,
                    title=str(action.get("title") or "Operator goal")[:512],
                    description=str(action.get("description") or "")[:10000],
                    status="active",
                    completion_criteria=criteria,
                    priority=5,
                    position=int(max_pos or 0) + 1,
                )
                session.add(goal)
                await session.flush()
                await record_event(
                    session,
                    "goal.created",
                    engagement_id=engagement_id,
                    session_id=session_id,
                    actor=decided_by,
                    payload={
                        "goal_id": goal.id,
                        "title": goal.title,
                        "status": "active",
                        "parent_id": None,
                    },
                )
                out["goal_id"] = goal.id
                summary = f"Added goal: {goal.title[:120]}"
                post_state["wake_engagement"] = engagement_id
            else:
                text = str(action.get("text") or "").strip()
                if not text:
                    raise APIError(400, "invalid_steering_action", "Hint text is empty")
                active_row = (
                    (
                        await session.execute(
                            select(ChatRun.id)
                            .where(
                                ChatRun.session_id == session_id,
                                ChatRun.status.in_(("queued", "running")),
                            )
                            .order_by(ChatRun.created_at.desc(), ChatRun.id.desc())
                            .limit(1)
                        )
                    )
                    .first()
                )
                active_run_id = active_row[0] if active_row is not None else None
                cm_entry = (
                    self.chat_manager._active.get(session_id)
                    if self.chat_manager is not None
                    else None
                )
                if active_run_id is not None:
                    run_id = active_run_id
                    steered = True
                    post_state["steer_queue"] = (
                        cm_entry.get("operator_messages")
                        if cm_entry is not None
                        and cm_entry.get("run_id") == active_run_id
                        else None
                    )
                else:
                    run_id = str(uuid.uuid4())
                    steered = False
                    post_state["new_run_session"] = session_id

                msg = ChatMessage(
                    session_id=session_id,
                    run_id=run_id,
                    role="user",
                    content=text,
                    payload={"steering_hint": True},
                )
                session.add(msg)
                await session.flush()
                if not steered:
                    session.add(
                        ChatRun(
                            id=run_id,
                            session_id=session_id,
                            status="queued",
                            prompt_message_id=msg.id,
                            created_at=now,
                        )
                    )
                    await session.flush()
                await record_event(
                    session,
                    "chat.message_created",
                    engagement_id=engagement_id,
                    session_id=session_id,
                    actor=decided_by,
                    payload={
                        "session_id": session_id,
                        "message_id": msg.id,
                        "role": "user",
                        "run_id": run_id,
                    },
                )
                out["run_id"] = run_id
                out["message_id"] = msg.id
                out["steered_into_run"] = steered
                summary = (
                    "Steered active chat run with operator guidance"
                    if steered
                    else "Queued operator guidance chat run"
                )

            await session.execute(
                update(SteeringAction)
                .where(SteeringAction.id == action_id)
                .values(result_summary=summary)
            )
            out["result_summary"] = summary
            await write_audit(
                session,
                action="steering.applied",
                actor=decided_by,
                target_type="steering_action",
                target_id=action_id,
                diff=redact_data({"session_id": session_id, "kind": kind, "action": action}),
            )
            return out

        try:
            result = await run_write_tx(self.session_factory, _apply_tx)
        except IntegrityError as exc:
            raise APIError(
                409,
                "chat_run_active",
                "A chat run became active while applying steering",
            ) from exc

        # Post-commit side effects only; never run network/LLM/DB waits in tx.
        scope_val = post_state.get("standalone_scope")
        if scope_val is not None and self.chat_manager is not None:
            self.chat_manager.set_cached_scope(session_id, scope_val)

        q = post_state.get("steer_queue")
        hint_text = str(action.get("text") or "").strip()
        if q is not None:
            q.put_nowait(hint_text)
        elif result.get("steered_into_run") and self.chat_manager is not None:
            entry = self.chat_manager._active.get(session_id)
            if entry is not None and entry.get("run_id") == result.get("run_id"):
                entry["operator_messages"].put_nowait(hint_text)

        if post_state.get("new_run_session") and self.chat_manager is not None:
            await self.chat_manager.wake_session(session_id)

        waker = getattr(self.chat_manager, "task_waker", None) if self.chat_manager else None
        target_eid = post_state.get("wake_engagement")
        if waker is not None and target_eid:
            try:
                res = waker(target_eid)
                if asyncio.iscoroutine(res):
                    asyncio.create_task(res)
            except Exception:  # noqa: BLE001 - post-commit wake best effort
                pass

        return result


__all__ = ["SteeringEngine"]
