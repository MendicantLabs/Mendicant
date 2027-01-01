"""LLM profile pool with encrypted key resolution, admission, failover and accounting."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import httpx
from sqlalchemy import func, select, update

from mendicant.db.models import (
    AppSetting,
    Engagement,
    LLMCallRecord,
    LLMPool,
    LLMProfile,
    LLMUsageEvent,
    RoleConfig,
)
from mendicant.db.tx import run_read_tx, run_write_tx
from mendicant.events.outbox import record_event
from mendicant.evidence.artifacts import save_artifact
from mendicant.inference.registry import get_adapter, normalize_protocol
from mendicant.inference.types import InferenceRequest, ReasoningOptions, adapter_profile_from_obj
from mendicant.llm.types import LLMCallResult, LLMError, UsageLimitExceeded
from mendicant.security.crypto import decrypt_value
from mendicant.security.redaction import register_secret_value
from mendicant.security.ssrf import validate_outbound_url

logger = logging.getLogger("mendicant.llm.pool")

_RETRYABLE_KINDS = {"rate_limit", "server", "timeout", "transport", "auth"}
_COOLDOWN_S = {"rate_limit": 15.0, "auth": 30.0, "server": 5.0, "transport": 5.0, "timeout": 10.0}


@dataclass
class ResolvedProfile:
    profile_id: str
    name: str
    protocol: str
    model: str
    base_url: str
    api_key: str | None = None
    temperature: float | None = None
    max_tokens: int | None = None
    timeout_s: float = 300.0
    max_concurrent: int = 0
    context_window_k: int | None = None
    extra_params: dict = field(default_factory=dict)
    reasoning_effort: str | None = None
    reasoning_budget_tokens: int | None = None


@dataclass
class _Slot:
    profile: ResolvedProfile
    semaphore: asyncio.Semaphore | None
    cooldown_until: float = 0.0
    active_count: int = 0
    health: str = "unknown"
    generation: int = 0
    is_default: bool = False
    is_planner_default: bool = False
    is_worker_default: bool = False
    pool_id: str | None = None


def _pool_member_ids(members: Any) -> list[str]:
    if not isinstance(members, list):
        return []
    out: list[str] = []
    for item in members:
        if isinstance(item, str):
            out.append(item)
        elif isinstance(item, dict):
            pid = item.get("profile_id") or item.get("id")
            if isinstance(pid, str):
                out.append(pid)
    return out


async def _acquire_slot(slot: _Slot, cancel_event: asyncio.Event | None) -> asyncio.Semaphore | None:
    """Acquire slot concurrency gate if present and return the exact semaphore acquired."""
    sem = slot.semaphore
    if sem is None:
        if cancel_event is not None and cancel_event.is_set():
            raise LLMError("LLM call cancelled before admission", kind="cancelled")
        return None
    if cancel_event is not None and cancel_event.is_set():
        raise LLMError("LLM call cancelled before admission", kind="cancelled")
    if cancel_event is None:
        await sem.acquire()
        return sem
    acquire_task = asyncio.create_task(sem.acquire())
    cancel_task = asyncio.create_task(cancel_event.wait())
    try:
        done, _ = await asyncio.wait(
            {acquire_task, cancel_task}, return_when=asyncio.FIRST_COMPLETED
        )
        if acquire_task in done and not cancel_event.is_set():
            return sem
        if acquire_task in done:
            sem.release()
        if not acquire_task.done():
            acquire_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await acquire_task
        raise LLMError("LLM call cancelled while waiting for slot", kind="cancelled")
    finally:
        if not cancel_task.done():
            cancel_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await cancel_task


async def _run_with_cancel(factory: Callable[[], Any], cancel_event: asyncio.Event | None) -> Any:
    if cancel_event is None:
        return await factory()
    if cancel_event.is_set():
        raise LLMError("LLM call cancelled", kind="cancelled")
    call_task = asyncio.create_task(factory())
    cancel_task = asyncio.create_task(cancel_event.wait())
    try:
        done, _ = await asyncio.wait({call_task, cancel_task}, return_when=asyncio.FIRST_COMPLETED)
        if call_task in done:
            return call_task.result()
        call_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await call_task
        raise LLMError("LLM call cancelled", kind="cancelled")
    finally:
        if not cancel_task.done():
            cancel_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await cancel_task


def _estimate_tokens(messages: list[dict], system_prompt: str | None) -> int:
    total = len(system_prompt or "")
    for msg in messages:
        try:
            total += len(json.dumps(msg, default=str, ensure_ascii=False))
        except Exception:
            total += len(str(msg))
    return total // 4


def _compact_tool_messages(messages: list[dict]) -> list[dict]:
    out: list[dict] = []
    for msg in messages:
        item = dict(msg)
        if item.get("role") == "tool":
            content = str(item.get("content") or "")
            if len(content) > 1500:
                aid = item.get("artifact_id") or "inline"
                marker = "artifact_id="
                if marker in content:
                    snippet = content[content.index(marker) : content.index(marker) + 60].split("]")[0]
                    aid = snippet.split("=", 1)[1] if "=" in snippet else aid
                item["content"] = f"{content[:400]}\n...[compacted; artifact_id={aid}]...\n{content[-400:]}"
        out.append(item)
    return out


class LLMProfilePool:
    """Pool of enabled LLM profiles. Explicit profile_id calls never fail over silently."""

    def __init__(
        self,
        session_factory,
        *,
        http_client: httpx.AsyncClient | None = None,
        artifact_root: Path | None = None,
    ) -> None:
        self.session_factory = session_factory
        self.http_client = http_client or httpx.AsyncClient(follow_redirects=False, timeout=300.0)
        self._owns_client = http_client is None
        self.artifact_root = artifact_root
        self._slots: dict[str, _Slot] = {}
        self._ordered_ids: list[str] = []
        self._pool_member_ids: list[str] = []
        self._pool_id: str | None = None
        self._default_profile_id: str | None = None
        self._planner_profile_id: str | None = None
        self._worker_profile_id: str | None = None
        self._role_bindings: dict[str, str] = {}
        self._reload_lock = asyncio.Lock()
        self._generation = 0

    async def reload_from_db(self) -> None:
        async with self._reload_lock:
            async def _load(session):
                profiles = list(
                    (
                        await session.execute(
                            select(LLMProfile).where(LLMProfile.enabled.is_(True)).order_by(
                                LLMProfile.is_default.desc(),
                                LLMProfile.created_at.asc(),
                                LLMProfile.id.asc(),
                            )
                        )
                    ).scalars()
                )
                role_rows = (await session.execute(select(RoleConfig))).scalars().all()
                settings_rows = (
                    await session.execute(
                        select(AppSetting).where(
                            AppSetting.key.in_(("global_llm_profile_id",))
                        )
                    )
                ).scalars().all()
                pool_row = (
                    await session.execute(select(LLMPool).order_by(LLMPool.created_at.asc()).limit(1))
                ).scalars().first()
                return profiles, role_rows, settings_rows, pool_row

            profiles, role_rows, settings_rows, pool_row = await run_read_tx(self.session_factory, _load)
            old_slots = self._slots
            new_slots: dict[str, _Slot] = {}
            ordered_ids: list[str] = []
            for row in profiles:
                base_url = row.base_url or ""
                try:
                    validate_outbound_url(
                        base_url, allow_private=True, allow_loopback=True, resolve_dns=False
                    )
                except ValueError as exc:
                    logger.warning("skipping profile %s with invalid base_url: %s", row.id, exc)
                    continue
                api_key: str | None = None
                if row.api_key_ciphertext and row.api_key_nonce:
                    try:
                        api_key = decrypt_value(
                            row.api_key_ciphertext,
                            row.api_key_nonce,
                            aad=f"llm_profile:{row.id}:api_key",
                        )
                    except Exception as exc:
                        logger.warning("could not decrypt profile %s key: %s", row.id, type(exc).__name__)
                elif row.api_key_env:
                    api_key = os.environ.get(row.api_key_env)
                if api_key:
                    register_secret_value(api_key)
                try:
                    protocol = normalize_protocol(row.protocol)
                except ValueError:
                    protocol = str(row.protocol or "")
                resolved = ResolvedProfile(
                    profile_id=row.id,
                    name=row.name,
                    protocol=protocol,
                    model=row.model,
                    base_url=base_url,
                    api_key=api_key,
                    temperature=row.temperature,
                    max_tokens=row.max_tokens,
                    timeout_s=float(row.timeout_s if row.timeout_s is not None else 300.0),
                    max_concurrent=int(row.max_concurrent if row.max_concurrent is not None else 0),
                    context_window_k=row.context_window_k,
                    extra_params=dict(row.extra_params or {}),
                    reasoning_effort=row.reasoning_effort,
                    reasoning_budget_tokens=row.reasoning_budget_tokens,
                )
                old = old_slots.get(row.id)
                if old is not None and old.profile.max_concurrent == resolved.max_concurrent:
                    slot = _Slot(
                        profile=resolved,
                        semaphore=old.semaphore,
                        cooldown_until=0.0,
                        active_count=old.active_count,
                        health="ok" if old.health != "auth_error" else "unknown",
                        generation=old.generation + 1,
                    )
                else:
                    sem = asyncio.Semaphore(resolved.max_concurrent) if resolved.max_concurrent > 0 else None
                    slot = _Slot(profile=resolved, semaphore=sem)
                slot.is_default = bool(row.is_default)
                slot.is_planner_default = bool(row.is_planner_default)
                slot.is_worker_default = bool(row.is_worker_default)
                new_slots[row.id] = slot
                ordered_ids.append(row.id)

            self._slots = new_slots
            self._ordered_ids = ordered_ids
            self._role_bindings = {
                r.role: r.llm_profile_id for r in role_rows if r.llm_profile_id in new_slots
            }
            self._default_profile_id = next(
                (pid for pid, s in new_slots.items() if s.is_default), None
            )
            self._planner_profile_id = next(
                (pid for pid, s in new_slots.items() if s.is_planner_default), None
            )
            self._worker_profile_id = next(
                (pid for pid, s in new_slots.items() if s.is_worker_default), None
            )
            self._pool_id = pool_row.id if pool_row is not None else None
            member_ids: list[str] = []
            if pool_row is not None:
                member_ids = [pid for pid in _pool_member_ids(pool_row.members) if pid in new_slots]
            self._pool_member_ids = member_ids
            for pid in ordered_ids:
                if pid not in self._pool_member_ids:
                    self._pool_member_ids.append(pid)
            settings_map = {s.key: (s.value_json or {}).get("v") for s in settings_rows if isinstance(s.value_json, dict)}
            if not self._default_profile_id and settings_map.get("global_llm_profile_id") in new_slots:
                self._default_profile_id = settings_map["global_llm_profile_id"]

    async def _ensure_loaded(self) -> None:
        if not self._slots:
            await self.reload_from_db()

    async def resolve_profile(
        self,
        *,
        role: str | None = None,
        profile_id: str | None = None,
        engagement_id: str | None = None,
        task_config: dict | None = None,
    ) -> ResolvedProfile:
        await self._ensure_loaded()
        selected_id: str | None = None
        if profile_id is not None:
            if profile_id not in self._slots:
                raise LLMError(f"explicit LLM profile not found or disabled: {profile_id}", kind="bad_request")
            selected_id = profile_id
        else:
            role_bindings = (task_config or {}).get("role_bindings") or {}
            if role and isinstance(role_bindings, dict) and role_bindings.get(role) in self._slots:
                selected_id = role_bindings[role]
            elif role and self._role_bindings.get(role) in self._slots:
                selected_id = self._role_bindings[role]
            else:
                if role in ("planner", "decomposer"):
                    selected_id = self._planner_profile_id
                elif role == "worker":
                    selected_id = self._worker_profile_id
                selected_id = (
                    selected_id
                    or self._default_profile_id
                    or (self._ordered_ids[0] if self._ordered_ids else None)
                )
        if selected_id is None or selected_id not in self._slots:
            raise LLMError("no enabled LLM profiles configured", kind="bad_request")
        resolved = self._slots[selected_id].profile
        return resolved

    def _candidates(self, primary: ResolvedProfile, allow_failover: bool) -> list[str]:
        ids = [primary.profile_id]
        if allow_failover:
            ordered = list(self._pool_member_ids) + [p for p in self._ordered_ids if p not in self._pool_member_ids]
            ids.extend(pid for pid in ordered if pid != primary.profile_id and pid in self._slots)
        return ids

    async def _check_budget(
        self,
        engagement_id: str | None,
        candidate: ResolvedProfile,
        *,
        role: str,
        session_id: str | None,
        intent_id: str | None,
        correlation_id: str,
    ) -> None:
        if not engagement_id:
            return

        async def _read(session):
            return await session.get(Engagement, engagement_id)

        eng = await run_read_tx(self.session_factory, _read)
        if eng is None:
            return
        metric = ""
        used: float = 0
        budget: float = 0
        if eng.token_budget is not None and (eng.tokens_used or 0) >= eng.token_budget:
            metric, used, budget = "tokens", float(eng.tokens_used or 0), float(eng.token_budget)
        elif eng.cost_budget_usd is not None and eng.cost_usd is not None and eng.cost_usd >= eng.cost_budget_usd:
            metric, used, budget = "cost_usd", float(eng.cost_usd), float(eng.cost_budget_usd)
        elif eng.time_budget_s is not None and eng.started_at is not None:
            start = eng.started_at
            now = datetime.now(timezone.utc)
            if start.tzinfo is None:
                start = start.replace(tzinfo=timezone.utc)
            elapsed = (now - start).total_seconds()
            if elapsed >= eng.time_budget_s:
                metric, used, budget = "time_s", elapsed, float(eng.time_budget_s)
        if not metric:
            return
        call_id = str(uuid.uuid4())

        async def _write(session):
            row = await session.get(Engagement, engagement_id)
            if row is not None:
                row.status = "paused"
                row.status_reason = "budget_exhausted"
                row.state_version = (row.state_version or 0) + 1
            session.add(
                LLMCallRecord(
                    id=call_id,
                    engagement_id=engagement_id,
                    session_id=session_id,
                    intent_id=intent_id,
                    role=role,
                    llm_profile_id=candidate.profile_id,
                    model=candidate.model,
                    correlation_id=correlation_id,
                    tool_calls=None,
                    status="usage_limited",
                    latency_ms=0.0,
                )
            )
            await record_event(
                session,
                "task.budget_warning",
                engagement_id=engagement_id,
                payload={"metric": metric, "used": used, "budget": budget, "pct": 100.0},
                correlation_id=correlation_id,
            )

        await run_write_tx(self.session_factory, _write)
        raise UsageLimitExceeded(f"{metric} budget exhausted")

    async def _persist_failure(
        self,
        *,
        candidate: ResolvedProfile,
        role: str,
        engagement_id: str | None,
        session_id: str | None,
        intent_id: str | None,
        correlation_id: str,
        kind: str,
        latency_ms: float,
        status_override: str | None = None,
    ) -> None:
        call_id = str(uuid.uuid4())
        status = status_override or ("cancelled" if kind == "cancelled" else "error")

        async def _write(session):
            session.add(
                LLMCallRecord(
                    id=call_id,
                    engagement_id=engagement_id,
                    session_id=session_id,
                    intent_id=intent_id,
                    role=role,
                    llm_profile_id=candidate.profile_id,
                    model=candidate.model,
                    correlation_id=correlation_id,
                    status=status,
                    latency_ms=round(latency_ms, 3),
                )
            )
            session.add(
                LLMUsageEvent(
                    profile_id=candidate.profile_id,
                    pool_id=self._pool_id,
                    agent_name=role,
                    priority=10,
                    ok=False,
                    error_class=kind,
                    input_tokens=0,
                    output_tokens=0,
                    cached_tokens=0,
                    cache_read_tokens=0,
                    latency_ms=round(latency_ms, 3),
                    cost_usd=None,
                    correlation_id=correlation_id,
                    llm_call_id=call_id,
                    engagement_id=engagement_id,
                    role=role,
                )
            )
            await session.flush()

        try:
            await run_write_tx(self.session_factory, _write)
        except Exception as exc:
            logger.warning("failed to persist LLM failure usage row: %s", exc)

    async def _persist_success(
        self,
        *,
        candidate: ResolvedProfile,
        role: str,
        messages: list[dict],
        tools: list[dict] | None,
        system_prompt: str | None,
        result: LLMCallResult,
        engagement_id: str | None,
        session_id: str | None,
        intent_id: str | None,
        correlation_id: str,
        latency_ms: float,
    ) -> None:
        call_id = str(uuid.uuid4())
        slot = self._slots.get(candidate.profile_id)
        req_payload = {
            "model": candidate.model,
            "system_prompt": system_prompt,
            "messages": messages,
            "tools": tools or [],
        }
        res_payload = {
            "content": result.content,
            "tool_calls": [
                {"id": tc.id, "name": tc.name, "arguments": tc.arguments} for tc in result.tool_calls
            ],
            "usage": {
                "input_tokens": result.input_tokens,
                "output_tokens": result.output_tokens,
                "cache_read_tokens": result.cache_read_tokens,
            },
            "finish_reason": result.finish_reason,
        }
        req_bytes = json.dumps(req_payload, default=str, ensure_ascii=False).encode("utf-8")
        res_bytes = json.dumps(res_payload, default=str, ensure_ascii=False).encode("utf-8")
        total_tokens = int(result.input_tokens or 0) + int(result.output_tokens or 0)

        async def _write(session):
            req_art = await save_artifact(
                session,
                req_bytes,
                engagement_id=engagement_id,
                kind="llm_request",
                filename=f"llm-request-{call_id}.json",
                mime_type="application/json",
                artifact_root=self.artifact_root,
            )
            res_art = await save_artifact(
                session,
                res_bytes,
                engagement_id=engagement_id,
                kind="llm_response",
                filename=f"llm-response-{call_id}.json",
                mime_type="application/json",
                artifact_root=self.artifact_root,
            )
            session.add(
                LLMCallRecord(
                    id=call_id,
                    engagement_id=engagement_id,
                    session_id=session_id,
                    intent_id=intent_id,
                    role=role,
                    llm_profile_id=candidate.profile_id,
                    model=result.model or candidate.model,
                    correlation_id=correlation_id,
                    request_artifact_id=req_art.id,
                    response_artifact_id=res_art.id,
                    tool_calls=res_payload["tool_calls"],
                    status="ok",
                    latency_ms=round(latency_ms, 3),
                )
            )
            session.add(
                LLMUsageEvent(
                    profile_id=candidate.profile_id,
                    pool_id=slot.pool_id if slot else self._pool_id,
                    agent_name=role,
                    priority=10,
                    ok=True,
                    error_class=None,
                    input_tokens=int(result.input_tokens or 0),
                    output_tokens=int(result.output_tokens or 0),
                    cached_tokens=int(result.cache_read_tokens or 0),
                    cache_read_tokens=int(result.cache_read_tokens or 0),
                    latency_ms=round(latency_ms, 3),
                    cost_usd=result.cost_usd,
                    correlation_id=correlation_id,
                    llm_call_id=call_id,
                    engagement_id=engagement_id,
                    role=role,
                )
            )
            if engagement_id:
                values: dict[str, Any] = {
                    "tokens_used": func.coalesce(Engagement.tokens_used, 0) + total_tokens,
                }
                if result.cost_usd is not None:
                    values["cost_usd"] = func.coalesce(Engagement.cost_usd, 0.0) + result.cost_usd
                await session.execute(
                    update(Engagement).where(Engagement.id == engagement_id).values(**values)
                )
            await record_event(
                session,
                "llm.usage_recorded",
                engagement_id=engagement_id,
                payload={
                    "llm_call_id": call_id,
                    "profile_id": candidate.profile_id,
                    "role": role,
                    "session_id": session_id,
                    "intent_id": intent_id,
                    "input_tokens": int(result.input_tokens or 0),
                    "output_tokens": int(result.output_tokens or 0),
                    "cached_tokens": int(result.cache_read_tokens or 0),
                    "cost_usd": result.cost_usd,
                },
                correlation_id=correlation_id,
            )

        await run_write_tx(self.session_factory, _write)

    async def complete(
        self,
        *,
        role: str,
        messages: list[dict],
        tools: list[dict] | None = None,
        system_prompt: str | None = None,
        profile_id: str | None = None,
        engagement_id: str | None = None,
        session_id: str | None = None,
        intent_id: str | None = None,
        correlation_id: str | None = None,
        cancel_event: asyncio.Event | None = None,
        on_delta: Callable | None = None,
        max_tokens: int | None = None,
        temperature: float | None = None,
        tool_choice: Any = None,
        task_config: dict | None = None,
        reasoning: ReasoningOptions | None = None,
        extra_params: dict | None = None,
    ) -> LLMCallResult:
        """Run a completion; implicit calls fail over on retryable errors, pinned calls do not."""
        await self._ensure_loaded()
        primary = await self.resolve_profile(
            role=role,
            profile_id=profile_id,
            engagement_id=engagement_id,
            task_config=task_config,
        )
        candidate_ids = self._candidates(primary, allow_failover=profile_id is None)
        cid = correlation_id or str(uuid.uuid4())
        last_error: LLMError | None = None
        attempted = 0

        for idx, pid in enumerate(candidate_ids):
            slot = self._slots.get(pid)
            if slot is None:
                continue
            candidate = slot.profile
            if cancel_event is not None and cancel_event.is_set():
                raise LLMError("LLM call cancelled", kind="cancelled")
            # Budget is checked before any provider HTTP on this call.
            await self._check_budget(
                engagement_id,
                candidate,
                role=role,
                session_id=session_id,
                intent_id=intent_id,
                correlation_id=cid,
            )
            has_more = idx + 1 < len(candidate_ids)
            if slot.cooldown_until > time.monotonic() and (has_more or profile_id is None):
                if has_more:
                    continue
            acquired = False
            acquired_sem: asyncio.Semaphore | None = None
            slot.active_count += 1
            start = time.monotonic()
            try:
                acquired_sem = await _acquire_slot(slot, cancel_event)
                acquired = True
                attempted += 1
                eff_max = max_tokens if max_tokens is not None else candidate.max_tokens
                msgs = [dict(m) for m in messages]
                if candidate.context_window_k:
                    cap_tokens = candidate.context_window_k * 1000
                    reserve_max = eff_max if eff_max is not None else min(4096, max(256, cap_tokens // 4))
                    guard_max = min(int(reserve_max), cap_tokens - 64) if cap_tokens > 64 else int(reserve_max)
                    est = _estimate_tokens(msgs, system_prompt)
                    if est + guard_max > cap_tokens:
                        msgs = _compact_tool_messages(msgs)
                        est = _estimate_tokens(msgs, system_prompt)
                    if est + guard_max > cap_tokens:
                        raise LLMError(
                            f"estimated context {est + guard_max} exceeds context window {cap_tokens}",
                            kind="context_overflow",
                        )
                call_max = max_tokens if max_tokens is not None else candidate.max_tokens
                call_temp = temperature if temperature is not None else candidate.temperature
                req_reasoning = reasoning
                if req_reasoning is None and (candidate.reasoning_effort or candidate.reasoning_budget_tokens):
                    req_reasoning = ReasoningOptions(
                        effort=candidate.reasoning_effort,
                        budget_tokens=candidate.reasoning_budget_tokens,
                    )
                use_stream = on_delta is not None

                async def _call() -> LLMCallResult:
                    try:
                        adapter = get_adapter(candidate.protocol)
                    except ValueError as exc:
                        raise LLMError(str(exc), kind="bad_request") from exc
                    ap = adapter_profile_from_obj(candidate, candidate.protocol, candidate.api_key)
                    req = InferenceRequest(
                        messages=msgs,
                        system_prompt=system_prompt,
                        tools=tools,
                        tool_choice=tool_choice,
                        max_tokens=call_max,
                        temperature=call_temp,
                        reasoning=req_reasoning,
                        extra_params=dict(extra_params or {}),
                    )
                    return await adapter.complete(
                        self.http_client,
                        ap,
                        req,
                        on_delta=on_delta,
                        cancel_event=cancel_event,
                        stream=use_stream,
                    )

                result = await _run_with_cancel(_call, cancel_event)
                latency_ms = (time.monotonic() - start) * 1000.0
                result.profile_id = candidate.profile_id
                result.model = result.model or candidate.model
                slot.cooldown_until = 0.0
                slot.health = "ok"
                await self._persist_success(
                    candidate=candidate,
                    role=role,
                    messages=msgs,
                    tools=tools,
                    system_prompt=system_prompt,
                    result=result,
                    engagement_id=engagement_id,
                    session_id=session_id,
                    intent_id=intent_id,
                    correlation_id=cid,
                    latency_ms=latency_ms,
                )
                return result
            except LLMError as exc:
                latency_ms = (time.monotonic() - start) * 1000.0
                last_error = exc
                if acquired or exc.kind == "context_overflow":
                    await self._persist_failure(
                        candidate=candidate,
                        role=role,
                        engagement_id=engagement_id,
                        session_id=session_id,
                        intent_id=intent_id,
                        correlation_id=cid,
                        kind=exc.kind,
                        latency_ms=latency_ms,
                    )
                if exc.kind in _COOLDOWN_S:
                    slot.cooldown_until = time.monotonic() + _COOLDOWN_S[exc.kind]
                    slot.health = "auth_error" if exc.kind == "auth" else "cooldown"
                if exc.kind not in _RETRYABLE_KINDS or profile_id is not None or not has_more:
                    raise
            finally:
                if acquired and acquired_sem is not None:
                    acquired_sem.release()
                slot.active_count = max(0, slot.active_count - 1)
        if last_error is not None:
            raise last_error
        raise LLMError("no LLM profile candidates attempted", kind="bad_request")

    def status(self) -> dict:
        now = time.monotonic()
        return {
            pid: {
                "model": slot.profile.model,
                "active": slot.active_count,
                "max_concurrent": slot.profile.max_concurrent,
                "cooldown_remaining_s": round(max(0.0, slot.cooldown_until - now), 3),
                "health": slot.health,
                "enabled": True,
            }
            for pid, slot in self._slots.items()
        }

    async def aclose(self) -> None:
        if self._owns_client:
            await self.http_client.aclose()


__all__ = ["LLMProfilePool", "ResolvedProfile", "UsageLimitExceeded"]
