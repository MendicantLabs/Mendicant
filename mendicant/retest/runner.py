"""One-click finding retest manager (PRD 6.9, FR-RET-01..06).

Runs an isolated retest session (``chat_sessions.kind='retest'``) through the real
``TurnRunner`` and ``ToolGate`` under the parent engagement's scope. Parent task
planner state and original finding status/evidence are never overwritten by a
retest: only ``findings.retest_status`` reflects the latest completed conclusion.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import json
import logging
import re
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from mendicant.agents.scope import EngagementScope
from mendicant.api.deps import write_audit
from mendicant.api.errors import APIError
from mendicant.db.models import (
    AssetNode,
    ChatMessage,
    ChatRun,
    ChatSession,
    Engagement,
    Finding,
    FindingAsset,
    FindingRetest,
    LLMProfile,
    RoleConfig,
)
from mendicant.db.tx import run_read_tx, run_write_tx
from mendicant.engine.policy_center import PolicyCenter
from mendicant.events.outbox import record_event
from mendicant.llm.prompts import get_default_prompt
from mendicant.llm.turn_runner import TurnRunner
from mendicant.llm.types import ToolDispatchResult
from mendicant.security.redaction import redact_text
from mendicant.tools.gate import ToolGate

logger = logging.getLogger("mendicant.retest.runner")

CONCLUSIONS = ("still_reproducible", "fixed", "cannot_confirm")
VERDICT_TOOL_NAME = "submit_retest_verdict"
VERDICT_TOOL_SCHEMA = {
    "type": "function",
    "function": {
        "name": VERDICT_TOOL_NAME,
        "description": "Submit the final structured retest verdict. Call exactly once when fresh evidence is gathered.",
        "parameters": {
            "type": "object",
            "properties": {
                "conclusion": {"type": "string", "enum": list(CONCLUSIONS)},
                "reasoning": {"type": "string", "description": "Technical comparison of original and fresh observations"},
                "evidence_step_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "tool_execution_id values from THIS retest run supporting the verdict",
                },
            },
            "required": ["conclusion", "reasoning", "evidence_step_ids"],
            "additionalProperties": False,
        },
    },
}


def validate_verdict_args(
    args: Any,
    produced_step_ids: list[str] | set[str],
) -> tuple[str, list[str], str]:
    """Validate raw submit_retest_verdict args against IDs produced this run.

    Returns ``(conclusion, cited_valid_ids, note)``. Raises ``ValueError`` on an
    unknown conclusion enum so the model can correct its tool call. Downgrades
    unevidenced positive/negative claims to ``cannot_confirm`` per PRD 6.9.
    """
    if not isinstance(args, dict):
        raise ValueError("verdict arguments must be an object")
    conclusion = args.get("conclusion")
    if conclusion not in CONCLUSIONS:
        raise ValueError(f"conclusion must be one of {list(CONCLUSIONS)}")
    raw_ids = args.get("evidence_step_ids")
    if raw_ids is None:
        raw_ids = []
    if not isinstance(raw_ids, list):
        raise ValueError("evidence_step_ids must be an array of strings")
    allowed = set(produced_step_ids)
    cited: list[str] = []
    for item in raw_ids:
        if isinstance(item, str) and item in allowed and item not in cited:
            cited.append(item)
    note = ""
    if conclusion in ("still_reproducible", "fixed") and not cited:
        conclusion = "cannot_confirm"
        note = "no verification evidence produced"
    return conclusion, cited, note


def _standalone_scope(target: str | None, asset_values: list[str]) -> dict[str, Any]:
    raw = (target or "").strip() or (asset_values[0].strip() if asset_values else "")
    is_cidr = "://" not in raw and "/" in raw and raw.split("/", 1)[1].isdigit()
    if "://" in raw:
        from urllib.parse import urlsplit

        candidate = urlsplit(raw).hostname or ""
    elif is_cidr:
        candidate = raw
    else:
        hostport = raw.split("/", 1)[0]
        candidate = hostport.rsplit(":", 1)[0] if hostport.count(":") == 1 and hostport.rsplit(":", 1)[1].isdigit() else hostport
    if not candidate:
        raise APIError(400, "scope_target_required", "Standalone finding retest needs a confirmed target or anchored asset")
    if candidate.startswith("*.") or "*" in candidate:
        raise APIError(400, "invalid_scope_target", "Retest scope target may not contain wildcards")
    networks: list[str] = []
    domains: list[str] = []
    try:
        if "/" in candidate:
            networks.append(str(ipaddress.ip_network(candidate, strict=False)))
        else:
            ipaddress.ip_address(candidate)
            networks.append(f"{candidate}/32" if ":" not in candidate else f"{candidate}/128")
    except ValueError:
        if not re.fullmatch(r"[A-Za-z0-9.-]+", candidate):
            raise APIError(400, "invalid_scope_target", "Retest scope target must be an IP, CIDR, or hostname") from None
        domains.append(candidate.lower())
    return {"allowed_networks": networks, "allowed_domains": domains, "denied_targets": [], "allowed_ports": []}


def _serialize_retest(row: FindingRetest) -> dict[str, Any]:
    return {
        "id": row.id,
        "retest_id": row.id,
        "finding_id": row.finding_id,
        "status": row.status,
        "conclusion": row.conclusion,
        "context_note": row.context_note,
        "constraints": row.constraints_text,
        "notes": row.notes,
        "session_id": row.session_id,
        "run_id": row.run_id,
        "llm_profile_id": row.llm_profile_id,
        "evidence_ids": list(row.evidence_ids or []),
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "finished_at": row.finished_at.isoformat() if row.finished_at else None,
        "client_request_id": row.client_request_id,
    }


class RetestManager:
    """Owns background retest runs bound to one application instance."""

    def __init__(
        self,
        session_factory: Any,
        *,
        pool: Any = None,
        tool_runtime: Any = None,
        tool_gate: Any = None,
    ) -> None:
        self.session_factory = session_factory
        self.pool = pool
        self.tool_runtime = tool_runtime
        self.tool_gate = tool_gate or ToolGate(session_factory, runtime=tool_runtime)
        self._tasks: dict[str, asyncio.Task] = {}
        self._cancel_events: dict[str, asyncio.Event] = {}
        self._traces: dict[str, list[dict[str, Any]]] = {}

    async def aclose(self) -> None:
        tasks = list(self._tasks.values())
        for t in tasks:
            if not t.done():
                t.cancel()
        for ev in self._cancel_events.values():
            ev.set()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
        self._cancel_events.clear()

    async def _ensure_pool(self) -> Any:
        if self.pool is None:
            from mendicant.llm.pool import LLMProfilePool

            self.pool = LLMProfilePool(self.session_factory)
        reload = getattr(self.pool, "reload_from_db", None)
        if reload is not None:
            await reload()
        return self.pool

    async def start_retest(self, finding_id: str, body: dict[str, Any] | None) -> tuple[dict[str, Any], bool]:
        """Validate and create a retest row + session + run, then schedule execution.

        Returns ``(public_retest_dict, created_new)``. Raises ``APIError`` on
        validation, scope confirmation, or concurrent-retest conflicts.
        """
        body = body or {}
        if not isinstance(body, dict):
            raise APIError(400, "invalid_body", "Request body must be a JSON object")
        context_note = str(body.get("context_note") or "")[:10000] or None
        constraints = str(body.get("constraints") or "")[:10000] or None
        llm_profile_id = body.get("llm_profile_id")
        if llm_profile_id is not None and (not isinstance(llm_profile_id, str) or not llm_profile_id.strip()):
            raise APIError(400, "invalid_profile", "llm_profile_id must be a non-empty string when supplied")
        client_request_id = body.get("client_request_id")
        if client_request_id is not None:
            if not isinstance(client_request_id, str) or not (8 <= len(client_request_id) <= 64) or not re.fullmatch(r"[A-Za-z0-9_.-]+", client_request_id):
                raise APIError(400, "invalid_client_request_id", "client_request_id must be 8..64 safe characters")

        created_holder: dict[str, Any] = {}

        async def _tx(session):
            if client_request_id:
                dup = await session.scalar(
                    select(FindingRetest).where(FindingRetest.client_request_id == client_request_id)
                )
                if dup is not None:
                    created_holder["row"] = dup
                    created_holder["created"] = False
                    return

            finding = await session.get(Finding, finding_id)
            if finding is None:
                raise APIError(404, "finding_not_found", "Finding not found")
            if finding.status == "retracted":
                raise APIError(409, "finding_retracted", "Retracted finding must be re-opened before retesting")

            active_id = await session.scalar(
                select(FindingRetest.id).where(
                    FindingRetest.finding_id == finding_id,
                    FindingRetest.status == "running",
                )
            )
            if active_id is not None:
                raise APIError(
                    409,
                    "retest_already_running",
                    "An active retest is already running for this finding",
                    {"retest_id": active_id},
                )

            if llm_profile_id is not None:
                prof = await session.get(LLMProfile, llm_profile_id)
                if prof is None:
                    raise APIError(404, "llm_profile_not_found", "Requested retest LLM profile not found")

            asset_rows = list(
                (
                    await session.execute(
                        select(AssetNode)
                        .join(FindingAsset, FindingAsset.asset_node_id == AssetNode.id)
                        .where(FindingAsset.finding_id == finding.id)
                    )
                ).scalars().all()
            )
            asset_values = [a.value for a in asset_rows if a.value]

            eng = None
            if finding.engagement_id is not None:
                eng = await session.get(Engagement, finding.engagement_id)
                if eng is None:
                    raise APIError(404, "engagement_not_found", "Parent engagement for this finding no longer exists")
                scope_dict = dict(eng.scope_json or {})
                retest_mode = eng.mode if eng.mode in ("recon", "guided", "auto") else "guided"
                always_ask = list((eng.config_json or {}).get("always_ask_categories") or [])
                revision = int(eng.policy_revision or 1)
            else:
                if body.get("scope_acknowledged") is not True:
                    raise APIError(
                        400,
                        "scope_confirmation_required",
                        "Standalone finding retest requires scope_acknowledged=true",
                    )
                target = body.get("target") if isinstance(body.get("target"), str) else None
                scope_dict = _standalone_scope(target, asset_values)
                retest_mode = "guided"
                always_ask = []
                revision = 1

            retest_id = str(uuid.uuid4())
            sess = ChatSession(
                id=str(uuid.uuid4()),
                engagement_id=finding.engagement_id,
                kind="retest",
                participant_role="retester",
                participant_subject_id=retest_id,
                participant_incarnation_id=retest_id,
                title=f"Retest: {finding.title}"[:250],
                mode="guided",
                llm_profile_id=llm_profile_id,
            )
            session.add(sess)
            await session.flush()

            retest_row = FindingRetest(
                id=retest_id,
                finding_id=finding.id,
                status="running",
                context_note=context_note,
                constraints_text=constraints,
                session_id=sess.id,
                llm_profile_id=llm_profile_id,
                evidence_ids=[],
                client_request_id=client_request_id,
            )
            session.add(retest_row)
            await session.flush()

            prompt_user = self._build_initial_prompt(
                finding, asset_values, scope_dict, context_note, constraints
            )
            msg = ChatMessage(
                session_id=sess.id,
                role="user",
                content=prompt_user,
                payload={"kind": "retest_prompt", "retest_id": retest_row.id},
            )
            session.add(msg)
            await session.flush()
            now = datetime.now(timezone.utc)
            run_row = ChatRun(
                id=str(uuid.uuid4()),
                session_id=sess.id,
                status="running",
                prompt_message_id=msg.id,
                started_at=now,
            )
            session.add(run_row)
            retest_row.run_id = run_row.id
            await session.flush()

            await write_audit(
                session,
                action="finding.retest_started",
                target_type="finding",
                target_id=finding.id,
                diff={"retest_id": retest_row.id, "session_id": sess.id},
            )
            await record_event(
                session,
                "retest.started",
                engagement_id=finding.engagement_id,
                session_id=sess.id,
                actor="retester",
                payload={
                    "retest_id": retest_row.id,
                    "finding_id": finding.id,
                    "session_id": sess.id,
                    "status": "running",
                },
            )
            created_holder.update(
                {
                    "row": retest_row,
                    "created": True,
                    "retest_id": retest_row.id,
                    "finding_id": finding.id,
                    "session_id": sess.id,
                    "engagement_id": finding.engagement_id,
                    "scope_dict": scope_dict,
                    "retest_mode": retest_mode,
                    "always_ask": always_ask,
                    "revision": revision,
                    "prompt_user": prompt_user,
                    "llm_profile_id": llm_profile_id,
                    "asset_values": asset_values,
                }
            )

        try:
            await run_write_tx(self.session_factory, _tx)
        except IntegrityError as exc:
            if client_request_id:
                existing = None
                async def _find_dup(s):
                    return await s.scalar(select(FindingRetest).where(FindingRetest.client_request_id == client_request_id))
                existing = await run_read_tx(self.session_factory, _find_dup)
                if existing is not None:
                    return _serialize_retest(existing), False
            raise APIError(409, "retest_already_running", "Could not start retest due to a concurrent retest") from exc

        row = created_holder["row"]
        public = _serialize_retest(row)
        if not created_holder["created"]:
            return public, False

        cancel_event = asyncio.Event()
        self._cancel_events[public["id"]] = cancel_event
        self._traces[public["id"]] = []
        task = asyncio.create_task(
            self._execute(created_holder, cancel_event),
            name=f"retest-{public['id'][:12]}",
        )
        self._tasks[public["id"]] = task
        task.add_done_callback(lambda _t, rid=public["id"]: self._tasks.pop(rid, None))
        return public, True

    @staticmethod
    def _build_initial_prompt(
        finding: Finding,
        asset_values: list[str],
        scope_dict: dict[str, Any],
        context_note: str | None,
        constraints: str | None,
    ) -> str:
        payload = {
            "finding_id": finding.id,
            "title": finding.title,
            "severity": finding.severity,
            "status": finding.status,
            "vuln_type": finding.vuln_type,
            "description": (finding.description or "")[:6000],
            "reproduction_steps": (finding.reproduction_steps or "")[:6000],
            "remediation": (finding.remediation or "")[:3000],
            "affected_assets": asset_values,
            "authorized_scope": scope_dict,
            "context_note": context_note,
            "constraints": constraints,
        }
        return (
            "Retest this single finding using fresh tool evidence inside the authorized scope only.\n"
            "Remember: cite tool_execution_id values returned by your tools in submit_retest_verdict.\n\n"
            + json.dumps(payload, indent=2, default=str)
        )

    def _verdict_call(self, args: Any, produced_ids: list[str]) -> tuple[dict[str, Any] | None, ToolDispatchResult]:
        try:
            conclusion, cited, note = validate_verdict_args(args, produced_ids)
        except ValueError as exc:
            return None, ToolDispatchResult(content=f"Invalid verdict: {exc}", is_error=True)
        reasoning = str(args.get("reasoning") or "").strip()[:8000]
        if note:
            reasoning = f"{reasoning}\n({note})".strip() if reasoning else note
        holder = {
            "conclusion": conclusion,
            "reasoning": reasoning,
            "evidence_ids": cited,
        }
        return holder, ToolDispatchResult(
            content=json.dumps({"accepted": True, "conclusion": conclusion, "evidence_ids": cited, "note": note}),
            is_error=False,
            metadata={"is_retest_verdict": True, "conclusion": conclusion},
        )

    async def _execute(self, ctx: dict[str, Any], cancel_event: asyncio.Event) -> None:
        retest_id = ctx["retest_id"]
        session_id = ctx["session_id"]
        eid = ctx["engagement_id"]
        produced_ids: list[str] = []
        verdict_holder: dict[str, Any] | None = None
        trace = self._traces.setdefault(retest_id, [])
        worker_id = f"retest:{retest_id[:8]}"

        policy_center = PolicyCenter(
            EngagementScope.from_dict(ctx["scope_dict"]),
            revision=ctx["revision"],
            mode=ctx["retest_mode"],
            always_ask_categories=ctx["always_ask"],
        )

        try:
            rc_row = await run_read_tx(
                self.session_factory,
                lambda s: s.get(RoleConfig, "retester"),
            )
            system_prompt = (rc_row.system_prompt if rc_row and rc_row.system_prompt else None) or get_default_prompt("retester")

            ext_defs = list(await self.tool_runtime.list_tool_defs(engagement_id=eid) or []) if self.tool_runtime is not None else []
            preferred = ("http_request", "bash", "read_artifact")
            chosen = []
            for pname in preferred:
                for d in ext_defs:
                    if getattr(d, "name", None) == pname and d not in chosen:
                        chosen.append(d)
            for d in ext_defs:
                nm = getattr(d, "name", "") or ""
                if nm.startswith("custom__") and d not in chosen:
                    chosen.append(d)
            tool_schemas = [d.to_openai_schema() for d in chosen[:14]] + [VERDICT_TOOL_SCHEMA]

            async def retest_dispatch(invocation, **kwargs) -> ToolDispatchResult:
                nonlocal verdict_holder
                if invocation.name == VERDICT_TOOL_NAME:
                    vh, resp = self._verdict_call(invocation.arguments, produced_ids)
                    if vh is not None:
                        verdict_holder = vh
                    trace.append(
                        {
                            "kind": "verdict",
                            "tool_name": VERDICT_TOOL_NAME,
                            "tool_call_id": invocation.id,
                            "args": invocation.arguments,
                            "content": resp.content,
                            "is_error": resp.is_error,
                            "conclusion": vh["conclusion"] if vh else None,
                        }
                    )
                    return resp

                res = await self.tool_gate.invoke(
                    invocation,
                    context=policy_center.context_for(eid, None, chat=False, session_id=session_id),
                    worker_id=worker_id,
                    session_id=session_id,
                    cancel_event=cancel_event,
                    actor="retester",
                )
                meta = dict(res.metadata or {})
                exec_id = meta.get("tool_execution_id")
                content = res.content
                if exec_id and not meta.get("blocked_by_scope"):
                    if exec_id not in produced_ids:
                        produced_ids.append(exec_id)
                    content = f"{content}\n[tool_execution_id={exec_id}]"
                outcome_keys = (
                    "exit_status", "exit_code", "timed_out", "blocked_by_scope",
                    "retrieval_status", "source_tool_execution_id", "source_exit_status",
                    "source_exit_code", "source_timed_out", "source_blocked_by_scope",
                )
                outcome = {key: meta.get(key) for key in outcome_keys if key in meta}
                trace.append(
                    {
                        "kind": "tool",
                        "tool_name": invocation.name,
                        "tool_call_id": invocation.id,
                        "args": invocation.arguments,
                        "content": content,
                        "is_error": bool(res.is_error),
                        "execution_id": exec_id if not meta.get("blocked_by_scope") else None,
                        "artifact_id": res.artifact_id,
                        **outcome,
                    }
                )
                return ToolDispatchResult(
                    content=content,
                    is_error=res.is_error,
                    artifact_id=res.artifact_id,
                    metadata=meta,
                )

            pool = await self._ensure_pool()
            temperature = rc_row.temperature if rc_row is not None else None
            final_text = ""
            failure_error: str | None = None
            was_cancelled = False

            runner = TurnRunner(pool, tool_dispatcher=retest_dispatch)
            async for ev in runner.run(
                role="retester",
                system_prompt=system_prompt,
                messages=[{"role": "user", "content": ctx["prompt_user"]}],
                tools=tool_schemas,
                profile_id=ctx["llm_profile_id"],
                mode=ctx["retest_mode"],
                engagement_id=eid,
                session_id=session_id,
                intent_id=None,
                max_tool_calls=24,
                cancel_event=cancel_event,
                max_tokens=None,
                temperature=temperature,
            ):
                etype = ev.get("type") or ev.get("event")
                if etype == "turn_completed":
                    final_text = ev.get("content") or ""
                elif etype == "turn_failed":
                    failure_error = str(ev.get("error") or "retest LLM call failed")
                elif etype == "turn_cancelled":
                    was_cancelled = True

            if cancel_event.is_set() or was_cancelled:
                await self._finalize(
                    retest_id, session_id, eid, "cancelled", None, trace, final_text,
                    "Retest cancelled by operator", [],
                )
                return
            if failure_error is not None:
                await self._finalize(
                    retest_id, session_id, eid, "failed", None, trace, final_text,
                    redact_text(failure_error)[:2000], [],
                )
                return

            if verdict_holder is None:
                conclusion = "cannot_confirm"
                reasoning = (final_text[:1000] + "\n\n" if final_text else "") + "Agent did not call submit_retest_verdict; no verification evidence produced"
                evidence_ids: list[str] = []
            else:
                conclusion = verdict_holder["conclusion"]
                reasoning = verdict_holder["reasoning"]
                evidence_ids = verdict_holder["evidence_ids"]

            summary_text = final_text or f"Retest concluded: {conclusion}."
            await self._finalize(
                retest_id, session_id, eid, "completed", conclusion, trace, summary_text,
                reasoning, evidence_ids,
            )
        except asyncio.CancelledError:
            with contextlib.suppress(Exception):
                await self._finalize(
                    retest_id, session_id, eid, "cancelled", None, trace, "",
                    "Retest cancelled", [],
                )
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning("retest %s failed with unexpected error: %s", retest_id, exc)
            with contextlib.suppress(Exception):
                await self._finalize(
                    retest_id, session_id, eid, "failed", None, trace, "",
                    redact_text(f"{type(exc).__name__}: {exc}")[:2000], [],
                )
        finally:
            self._cancel_events.pop(retest_id, None)
            self._traces.pop(retest_id, None)

    async def _finalize(
        self,
        retest_id: str,
        session_id: str,
        eid: str | None,
        run_status: str,
        conclusion: str | None,
        trace: list[dict[str, Any]],
        final_text: str,
        notes: str,
        evidence_ids: list[str],
    ) -> None:
        now = datetime.now(timezone.utc)

        async def _tx(session):
            row = await session.get(FindingRetest, retest_id)
            if row is None:
                return False
            already_terminal = row.status in ("cancelled", "failed", "completed")
            # Persist trace rows idempotently via a marker in retest notes payload.
            sess = await session.get(ChatSession, session_id)
            items_to_persist = list(trace)
            if sess is not None and items_to_persist:
                for item in items_to_persist:
                    msg = ChatMessage(
                        session_id=session_id,
                        run_id=row.run_id,
                        role="tool",
                        content=item.get("content") or "",
                        payload={
                            "tool_name": item.get("tool_name"),
                            "tool_call_id": item.get("tool_call_id"),
                            "is_error": bool(item.get("is_error")),
                            "tool_execution_id": item.get("execution_id"),
                            "artifact_id": item.get("artifact_id"),
                            "retest_id": retest_id,
                            "is_verdict_tool": item.get("kind") == "verdict",
                            "conclusion": item.get("conclusion"),
                            **{
                                key: item.get(key)
                                for key in (
                                    "exit_status", "exit_code", "timed_out", "blocked_by_scope",
                                    "retrieval_status", "source_tool_execution_id", "source_exit_status",
                                    "source_exit_code", "source_timed_out", "source_blocked_by_scope",
                                )
                                if key in item
                            },
                        },
                    )
                    session.add(msg)
                trace.clear()

            if already_terminal:
                # Ensure run row is marked cancelled if we exited via external cancel.
                await session.execute(
                    update(ChatRun)
                    .where(ChatRun.session_id == session_id, ChatRun.status.in_(("queued", "running")))
                    .values(status="cancelled" if row.status == "cancelled" else run_status, finished_at=now)
                )
                return False

            if final_text:
                session.add(
                    ChatMessage(
                        session_id=session_id,
                        run_id=row.run_id,
                        role="assistant",
                        content=final_text,
                        payload={"partial": False, "retest_id": retest_id, "conclusion": conclusion},
                    )
                )

            row.status = run_status
            row.conclusion = conclusion if run_status == "completed" else None
            row.notes = notes
            row.evidence_ids = list(evidence_ids)
            row.finished_at = now

            chat_status = "completed" if run_status == "completed" else ("cancelled" if run_status == "cancelled" else "failed")
            await session.execute(
                update(ChatRun)
                .where(ChatRun.id == row.run_id, ChatRun.status.in_(("queued", "running")))
                .values(status=chat_status, finished_at=now, error=notes[:1000] if run_status == "failed" else None)
            )

            if run_status == "completed" and conclusion in CONCLUSIONS:
                await session.execute(
                    update(Finding).where(Finding.id == row.finding_id).values(retest_status=conclusion)
                )
                event_kind = "retest.completed"
            elif run_status == "cancelled":
                event_kind = "retest.cancelled"
            else:
                event_kind = "retest.failed"

            await record_event(
                session,
                event_kind,
                engagement_id=eid,
                session_id=session_id,
                actor="retester",
                payload={
                    "retest_id": retest_id,
                    "finding_id": row.finding_id,
                    "session_id": session_id,
                    "status": run_status,
                    "conclusion": row.conclusion,
                    "evidence_ids": list(evidence_ids),
                },
            )
            if run_status == "completed":
                await write_audit(
                    session,
                    action="finding.retest_completed",
                    target_type="finding",
                    target_id=row.finding_id,
                    diff={"retest_id": retest_id, "conclusion": conclusion},
                )
            return True

        try:
            await run_write_tx(self.session_factory, _tx)
        except Exception as exc:  # noqa: BLE001
            logger.warning("retest finalize tx failed for %s: %s", retest_id, exc)

    async def cancel_retest(self, retest_id: str) -> dict[str, Any]:
        ev = self._cancel_events.get(retest_id)
        if ev is not None:
            ev.set()
        now = datetime.now(timezone.utc)

        async def _tx(session):
            row = await session.get(FindingRetest, retest_id)
            if row is None:
                raise APIError(404, "retest_not_found", "Retest not found")
            if row.status == "running":
                row.status = "cancelled"
                row.finished_at = now
                row.notes = row.notes or "Cancelled by operator"
                await session.execute(
                    update(ChatRun)
                    .where(ChatRun.id == row.run_id, ChatRun.status.in_(("queued", "running")))
                    .values(status="cancelled", finished_at=now)
                )
                await record_event(
                    session,
                    "retest.cancelled",
                    engagement_id=None,
                    session_id=row.session_id,
                    actor="operator",
                    payload={
                        "retest_id": row.id,
                        "finding_id": row.finding_id,
                        "status": "cancelled",
                        "conclusion": None,
                    },
                )
            return _serialize_retest(row)

        return await run_write_tx(self.session_factory, _tx)

    async def get_retest_detail(self, retest_id: str) -> dict[str, Any]:
        async def _q(session):
            row = await session.get(FindingRetest, retest_id)
            if row is None:
                raise APIError(404, "retest_not_found", "Retest not found")
            data = _serialize_retest(row)
            chat_session = await session.get(ChatSession, row.session_id) if row.session_id else None
            data["engagement_id"] = chat_session.engagement_id if chat_session else None
            msgs = list(
                (
                    await session.execute(
                        select(ChatMessage).where(ChatMessage.session_id == row.session_id).order_by(ChatMessage.id.asc())
                    )
                ).scalars().all()
            )
            data["messages"] = [
                {
                    "id": m.id,
                    "role": m.role,
                    "content": m.content,
                    "payload": m.payload if isinstance(m.payload, dict) else {},
                    "created_at": m.created_at.isoformat() if m.created_at else None,
                }
                for m in msgs
            ]
            return data

        detail = await run_read_tx(self.session_factory, _q)
        # Resolve artifacts for cited tool_execution_ids in a separate short read tx.
        step_ids = list(detail.get("evidence_ids") or [])
        if step_ids:
            from mendicant.db.models import ToolExecution

            async def _arts(s):
                rows = (
                    await s.execute(
                        select(ToolExecution).where(ToolExecution.id.in_(step_ids))
                    )
                ).scalars().all()
                return [
                    {
                        "id": t.id,
                        "tool_name": t.tool_name,
                        "artifact_id": t.artifact_id,
                        "exit_status": t.exit_status,
                        "download_url": f"/api/artifacts/{t.artifact_id}/raw" if t.artifact_id else None,
                    }
                    for t in rows
                ]

            detail["evidence_artifacts"] = await run_read_tx(self.session_factory, _arts)
        else:
            detail["evidence_artifacts"] = []
        return detail
