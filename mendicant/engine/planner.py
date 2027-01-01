"""Event-driven Planner: context builder, pure parser, state fingerprint, apply rules."""

from __future__ import annotations

import hashlib
import inspect
import ipaddress
import json
import logging
import re
import uuid
from datetime import datetime, timezone
from typing import Any, Callable
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from sqlalchemy import and_, func, or_, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from mendicant.agents.scope import EngagementScope
from mendicant.db.models import (
    AssetNode,
    Engagement,
    EngagementAsset,
    Evidence,
    Fact,
    FactAsset,
    Finding,
    FindingAsset,
    FindingEvidence,
    Goal,
    Intent,
    IntentAsset,
    RoleConfig,
    TaskPlan,
)
from mendicant.db.tx import run_read_tx, run_write_tx
from mendicant.engine.json_utils import extract_json_object
from mendicant.events.outbox import record_event
from mendicant.graphs.exploration import coverage, link_lineage
from mendicant.llm.prompts import get_default_prompt
from mendicant.llm.types import UsageLimitExceeded
from mendicant.security.redaction import redact_text
from mendicant.tools.policy_gate import CATEGORY_POLICY_CLASS

logger = logging.getLogger(__name__)

PLAN_STATUSES = ("pending", "in_progress", "done", "blocked", "skipped")
VULN_GOAL_KEYWORDS = ("vulnerab", "exploit", "cve", "xss", "idor", "sqli", "rce", "finding")
HIGH_IMPACT_TAGS = frozenset(
    {
        "exploit",
        "exploitation",
        "high_impact",
        "high-impact",
        "dos",
        "destructive",
        "bruteforce",
        "credential_attack",
        "password-auditing",
        "post-exploitation",
        "active-directory",
    }
)

_URL_RE = re.compile(r"https?://[^\s\"'<>)\]]+", re.IGNORECASE)
_IPV4_RE = re.compile(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w.])")

PLANNER_SCHEMA_HINT: dict[str, Any] = {
    "think_summary": "short rationale string",
    "plan_updates": [
        {
            "action": "upsert_step | mark_status",
            "step_key": "s1",
            "position": 1,
            "title": "step title",
            "status": "pending | in_progress | done | blocked | skipped",
            "depends_on_keys": [],
            "evidence_fact_ids": [],
        }
    ],
    "emit_intents": [
        {
            "instruction": "specific actionable instruction with in-scope target",
            "priority": 5,
            "goal_id": "goal uuid from goals",
            "plan_step_key": "s1",
            "asset_ids": [],
            "skill_tags": [],
            "allowed_mcp_categories": [],
            "depends_on_fact_ids": [],
        }
    ],
    "prove_goals": [{"goal_id": "goal uuid", "evidence_ids": [], "finding_ids": []}],
}

AVAILABLE_TOOL_CATEGORIES: list[str] = sorted(set(CATEGORY_POLICY_CLASS.keys()))[:40]


def _str_list(v: Any, *, max_items: int, max_len: int = 200) -> list[str]:
    if v is None:
        return []
    if not isinstance(v, list):
        raise ValueError("expected an array of strings")
    out: list[str] = []
    for item in v[:max_items]:
        if not isinstance(item, str):
            raise ValueError("expected string entries in array")
        s = item.strip()[:max_len]
        if s:
            out.append(s)
    return out


class PlanUpdate(BaseModel):
    model_config = ConfigDict(extra="ignore")

    action: str
    step_key: str
    position: int | None = None
    title: str | None = None
    status: str | None = None
    depends_on_keys: list[str] | None = None
    evidence_fact_ids: list[str] | None = None

    @field_validator("action", mode="before")
    @classmethod
    def _norm_action(cls, v: Any) -> str:
        if not isinstance(v, str):
            raise ValueError("plan update action must be a string")
        a = v.strip().lower()
        if a == "update_step":
            a = "upsert_step"
        if a not in ("upsert_step", "mark_status"):
            raise ValueError(f"unknown plan update action: {a!r}")
        return a

    @field_validator("step_key", mode="before")
    @classmethod
    def _clean_key(cls, v: Any) -> str:
        if not isinstance(v, str) or not v.strip():
            raise ValueError("step_key must be a non-empty string")
        key = re.sub(r"\s+", "_", v.strip())[:64]
        if not key:
            raise ValueError("step_key must be non-empty after sanitizing")
        return key

    @field_validator("title", mode="before")
    @classmethod
    def _clean_title(cls, v: Any) -> str | None:
        if v is None:
            return None
        if not isinstance(v, str):
            raise ValueError("title must be a string")
        s = v.strip()[:300]
        return s or None

    @field_validator("status", mode="before")
    @classmethod
    def _clean_status(cls, v: Any) -> str | None:
        if v is None:
            return None
        if not isinstance(v, str) or v.strip() not in PLAN_STATUSES:
            raise ValueError(f"invalid task plan status: {v!r}")
        return v.strip()

    @field_validator("position", mode="before")
    @classmethod
    def _clean_position(cls, v: Any) -> int | None:
        if v is None:
            return None
        if isinstance(v, bool):
            return None
        try:
            return int(v)
        except (TypeError, ValueError):
            raise ValueError("position must be an integer or null")

    @field_validator("depends_on_keys", mode="before")
    @classmethod
    def _clean_deps(cls, v: Any) -> list[str] | None:
        if v is None:
            return None
        raw = _str_list(v, max_items=50, max_len=64)
        return list(dict.fromkeys(re.sub(r"\s+", "_", k) for k in raw))

    @field_validator("evidence_fact_ids", mode="before")
    @classmethod
    def _clean_ev_facts(cls, v: Any) -> list[str] | None:
        if v is None:
            return None
        return list(dict.fromkeys(_str_list(v, max_items=50, max_len=64)))


class EmitIntent(BaseModel):
    model_config = ConfigDict(extra="ignore")

    instruction: str
    priority: int = 5
    goal_id: str | None = None
    plan_step_key: str | None = None
    asset_ids: list[str] = Field(default_factory=list)
    skill_tags: list[str] = Field(default_factory=list)
    allowed_mcp_categories: list[str] = Field(default_factory=list)
    depends_on_fact_ids: list[str] = Field(default_factory=list)

    @field_validator("instruction", mode="before")
    @classmethod
    def _clean_instruction(cls, v: Any) -> str:
        if not isinstance(v, str):
            raise ValueError("instruction must be a string")
        s = v.strip()
        if not s:
            raise ValueError("instruction must not be empty")
        return s[:4000]

    @field_validator("priority", mode="before")
    @classmethod
    def _clamp_priority(cls, v: Any) -> int:
        if v is None or isinstance(v, bool):
            return 5
        try:
            n = int(v)
        except (TypeError, ValueError) as exc:
            raise ValueError("priority must be an integer") from exc
        return max(1, min(10, n))

    @field_validator("goal_id", "plan_step_key", mode="before")
    @classmethod
    def _clean_opt_str(cls, v: Any) -> str | None:
        if v is None:
            return None
        if not isinstance(v, str):
            raise ValueError("expected string or null")
        s = v.strip()[:64]
        return s or None

    @field_validator("asset_ids", mode="before")
    @classmethod
    def _clean_asset_ids(cls, v: Any) -> list[str]:
        return list(dict.fromkeys(_str_list(v, max_items=50, max_len=64)))

    @field_validator("skill_tags", mode="before")
    @classmethod
    def _clean_tags(cls, v: Any) -> list[str]:
        return list(dict.fromkeys(_str_list(v, max_items=20, max_len=80)))

    @field_validator("allowed_mcp_categories", mode="before")
    @classmethod
    def _clean_cats(cls, v: Any) -> list[str]:
        return list(dict.fromkeys(_str_list(v, max_items=20, max_len=80)))

    @field_validator("depends_on_fact_ids", mode="before")
    @classmethod
    def _clean_dep_facts(cls, v: Any) -> list[str]:
        return list(dict.fromkeys(_str_list(v, max_items=50, max_len=64)))


class ProveGoal(BaseModel):
    model_config = ConfigDict(extra="ignore")

    goal_id: str
    evidence_ids: list[str] = Field(default_factory=list)
    finding_ids: list[str] = Field(default_factory=list)

    @field_validator("goal_id", mode="before")
    @classmethod
    def _clean_goal_id(cls, v: Any) -> str:
        if not isinstance(v, str) or not v.strip():
            raise ValueError("prove_goals goal_id must be non-empty string")
        return v.strip()[:64]

    @field_validator("evidence_ids", mode="before")
    @classmethod
    def _clean_ev_ids(cls, v: Any) -> list[str]:
        return list(dict.fromkeys(_str_list(v, max_items=50, max_len=64)))

    @field_validator("finding_ids", mode="before")
    @classmethod
    def _clean_f_ids(cls, v: Any) -> list[str]:
        return list(dict.fromkeys(_str_list(v, max_items=50, max_len=64)))


class PlannerOutput(BaseModel):
    model_config = ConfigDict(extra="ignore")

    think_summary: str = ""
    plan_updates: list[PlanUpdate] = Field(default_factory=list)
    emit_intents: list[EmitIntent] = Field(default_factory=list)
    prove_goals: list[ProveGoal] = Field(default_factory=list)
    item_errors: list[str] = Field(default_factory=list)

    @field_validator("think_summary", mode="before")
    @classmethod
    def _clean_summary(cls, v: Any) -> str:
        if v is None:
            return ""
        return str(v)[:500]

    @property
    def item_rejections(self) -> list[str]:
        return self.item_errors


def parse_planner_output(
    text: str,
    *,
    max_new_intents_per_wake: int = 4,
    max_plan_updates: int = 40,
) -> PlannerOutput:
    """Pure tolerant parser: per-item errors collected, outer schema errors raise ValueError."""
    obj = extract_json_object(text)
    if not isinstance(obj, dict):
        raise ValueError("planner output must be a JSON object")

    for key in ("plan_updates", "emit_intents", "prove_goals"):
        if key in obj and obj[key] is not None and not isinstance(obj[key], list):
            raise ValueError(f"planner outer field {key!r} must be an array")

    item_errors: list[str] = []

    def _parse_list(raw_list: Any, model_cls: type[BaseModel], label: str) -> list[Any]:
        items: list[Any] = []
        for idx, raw in enumerate(raw_list or []):
            if not isinstance(raw, dict):
                item_errors.append(f"{label}[{idx}]: item is not an object")
                continue
            try:
                items.append(model_cls.model_validate(raw))
            except ValidationError as exc:
                first = exc.errors()[0] if exc.errors() else {}
                loc = ".".join(str(p) for p in first.get("loc", ()))
                msg = str(first.get("msg", "invalid item"))[:120]
                item_errors.append(f"{label}[{idx}] ({loc}): {msg}")
        return items

    plan_updates = _parse_list(obj.get("plan_updates"), PlanUpdate, "plan_updates")
    emit_intents = _parse_list(obj.get("emit_intents"), EmitIntent, "emit_intents")
    prove_goals = _parse_list(obj.get("prove_goals"), ProveGoal, "prove_goals")

    max_pu = max(0, int(max_plan_updates))
    max_ni = max(0, int(max_new_intents_per_wake))

    out = PlannerOutput(
        think_summary=obj.get("think_summary") if isinstance(obj.get("think_summary"), (str, type(None))) else str(obj.get("think_summary")),
        plan_updates=plan_updates[:max_pu],
        emit_intents=emit_intents[:max_ni],
        prove_goals=prove_goals[:max_pu],
        item_errors=item_errors,
    )
    return out


def extract_explicit_targets(instruction: str) -> list[str]:
    """Extract URL targets and bare IPv4 literals from planner instruction text."""
    if not isinstance(instruction, str) or not instruction:
        return []
    out: list[str] = []
    for m in _URL_RE.finditer(instruction):
        raw = m.group(0).rstrip(".,;")
        try:
            host = urlsplit(raw).hostname
        except ValueError:
            host = None
        if host and raw not in out:
            out.append(raw)
    for m in _IPV4_RE.finditer(instruction):
        tok = m.group(0)
        prefix = instruction[max(0, m.start() - 10) : m.start()].lower()
        if prefix.endswith("version ") or prefix.endswith("v"):
            continue
        try:
            ipaddress.IPv4Address(tok)
        except ValueError:
            continue
        if tok not in out:
            out.append(tok)
    return out


async def _role_prompt(session: AsyncSession, role: str) -> tuple[str, RoleConfig | None]:
    rc = await session.get(RoleConfig, role)
    if rc is not None and isinstance(rc.system_prompt, str) and rc.system_prompt.strip():
        return rc.system_prompt, rc
    return get_default_prompt(role), rc


async def _maybe_call(cb: Callable | None, *args: Any) -> None:
    if cb is None:
        return
    res = cb(*args)
    if inspect.isawaitable(res):
        await res


class Planner:
    """LLM planner with DB validation, wake suppression, and goal proof validation."""

    def __init__(
        self,
        pool: Any,
        session_factory: Any,
        *,
        on_intents_enqueued: Callable[[], Any] | None = None,
        on_graph_change: Callable[[], Any] | None = None,
        on_all_root_goals_proven: Callable[[], Any] | None = None,
    ) -> None:
        self.pool = pool
        self.session_factory = session_factory
        self.on_intents_enqueued = on_intents_enqueued
        self.on_graph_change = on_graph_change
        self.on_all_root_goals_proven = on_all_root_goals_proven

    async def compute_state_fingerprint(
        self,
        session: AsyncSession,
        engagement_id: str,
        *,
        plan_hash: str | None = None,
        last_wake_fact_count: int = 0,
    ) -> tuple[str, dict[str, Any]]:
        open_count = int(
            await session.scalar(
                select(func.count()).select_from(Intent).where(
                    Intent.engagement_id == engagement_id, Intent.status == "queued"
                )
            )
            or 0
        )
        running_count = int(
            await session.scalar(
                select(func.count()).select_from(Intent).where(
                    Intent.engagement_id == engagement_id, Intent.status == "running"
                )
            )
            or 0
        )
        unproven_root_ids = sorted(
            list(
                (
                    await session.execute(
                        select(Goal.id).where(
                            Goal.engagement_id == engagement_id,
                            Goal.parent_id.is_(None),
                            Goal.status.notin_(("proven", "retracted")),
                        )
                    )
                ).scalars().all()
            )
        )
        if plan_hash is None:
            plan_rows = list(
                (
                    await session.execute(
                        select(TaskPlan)
                        .where(TaskPlan.engagement_id == engagement_id, TaskPlan.status != "skipped")
                        .order_by(TaskPlan.position.asc(), TaskPlan.step_key.asc())
                    )
                ).scalars().all()
            )
            plan_repr = [
                (p.step_key, p.status, p.title, sorted(list(p.depends_on_keys or []))) for p in plan_rows
            ]
            plan_hash = hashlib.sha256(
                json.dumps(plan_repr, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
            ).hexdigest()
        cov = await coverage(session, engagement_id)
        untested_count = int(cov.get("untested_count") or 0)
        fact_count_total = int(
            await session.scalar(
                select(func.count())
                .select_from(Fact)
                .where(Fact.engagement_id == engagement_id, Fact.retracted_at.is_(None))
            )
            or 0
        )
        new_fact_count = max(0, fact_count_total - int(last_wake_fact_count or 0))
        summary = {
            "open_intent_count": open_count,
            "running_intent_count": running_count,
            "unproven_root_goal_ids": unproven_root_ids,
            "plan_hash": plan_hash,
            "untested_asset_count": untested_count,
            "new_fact_count_since_last_wake": new_fact_count,
        }
        digest = hashlib.sha256(
            json.dumps(summary, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
        ).hexdigest()
        summary["fact_count_total"] = fact_count_total
        return digest, summary

    async def build_context(
        self,
        engagement_id: str,
        *,
        token_budget: int = 12000,
        mode: str = "guided",
        emergency_stop: bool = False,
        extra: dict | None = None,
    ) -> dict[str, Any]:
        async def _q(session: AsyncSession) -> dict[str, Any]:
            eng = await session.get(Engagement, engagement_id)
            if eng is None:
                raise ValueError(f"engagement {engagement_id!r} not found")
            scope_d = dict(eng.scope_json or {})
            scope_summary = {
                "allowed_networks": list(scope_d.get("allowed_networks") or [])[:20],
                "allowed_domains": list(scope_d.get("allowed_domains") or [])[:20],
                "network_count": len(scope_d.get("allowed_networks") or []),
                "domain_count": len(scope_d.get("allowed_domains") or []),
                "denied_targets": list(scope_d.get("denied_targets") or [])[:20],
                "denied_count": len(scope_d.get("denied_targets") or []),
                "allowed_ports": scope_d.get("allowed_ports"),
            }

            goals = list(
                (
                    await session.execute(
                        select(Goal)
                        .where(Goal.engagement_id == engagement_id, Goal.status != "retracted")
                        .order_by(Goal.parent_id.is_not(None), Goal.position.asc(), Goal.priority.desc(), Goal.id.asc())
                    )
                ).scalars().all()
            )
            plans = list(
                (
                    await session.execute(
                        select(TaskPlan)
                        .where(TaskPlan.engagement_id == engagement_id)
                        .order_by(TaskPlan.position.asc(), TaskPlan.created_at.asc())
                    )
                ).scalars().all()
            )
            facts_desc = list(
                (
                    await session.execute(
                        select(Fact)
                        .where(Fact.engagement_id == engagement_id, Fact.retracted_at.is_(None))
                        .order_by(Fact.created_at.desc(), Fact.id.desc())
                        .limit(20)
                    )
                ).scalars().all()
            )
            facts = list(reversed(facts_desc))
            fact_count_total = int(
                await session.scalar(
                    select(func.count())
                    .select_from(Fact)
                    .where(Fact.engagement_id == engagement_id, Fact.retracted_at.is_(None))
                )
                or 0
            )

            fact_asset_map: dict[str, list[str]] = {}
            if facts:
                fids = [f.id for f in facts]
                for fid, aid in (await session.execute(select(FactAsset.fact_id, FactAsset.asset_node_id).where(FactAsset.fact_id.in_(fids)))).all():
                    fact_asset_map.setdefault(str(fid), []).append(str(aid))

            verified = list(
                (
                    await session.execute(
                        select(Finding)
                        .where(Finding.engagement_id == engagement_id, Finding.status == "verified")
                        .order_by(Finding.created_at.desc(), Finding.id.asc())
                        .limit(20)
                    )
                ).scalars().all()
            )
            candidates = list(
                (
                    await session.execute(
                        select(Finding)
                        .where(Finding.engagement_id == engagement_id, Finding.status == "candidate")
                        .order_by(Finding.created_at.desc(), Finding.id.asc())
                        .limit(10)
                    )
                ).scalars().all()
            )
            finding_ids = [f.id for f in verified] + [f.id for f in candidates]
            f_asset_map: dict[str, list[str]] = {}
            f_ev_map: dict[str, list[str]] = {}
            if finding_ids:
                for fid, aid in (await session.execute(select(FindingAsset.finding_id, FindingAsset.asset_node_id).where(FindingAsset.finding_id.in_(finding_ids)))).all():
                    f_asset_map.setdefault(str(fid), []).append(str(aid))
                for fid, eid_row in (await session.execute(select(FindingEvidence.finding_id, FindingEvidence.evidence_id).where(FindingEvidence.finding_id.in_(finding_ids)))).all():
                    lst = f_ev_map.setdefault(str(fid), [])
                    if str(eid_row) not in lst:
                        lst.append(str(eid_row))
                for fid, ev_id in (
                    await session.execute(
                        select(Evidence.finding_id, Evidence.id).where(
                            Evidence.finding_id.in_(finding_ids), Evidence.engagement_id == engagement_id
                        )
                    )
                ).all():
                    if fid is None:
                        continue
                    lst = f_ev_map.setdefault(str(fid), [])
                    if str(ev_id) not in lst:
                        lst.append(str(ev_id))

            open_rows = list(
                (
                    await session.execute(
                        select(Intent)
                        .where(Intent.engagement_id == engagement_id, Intent.status.in_(("queued", "running")))
                        .order_by(Intent.priority.desc(), Intent.created_at.asc())
                        .limit(30)
                    )
                ).scalars().all()
            )
            # Portable scalar counts per status for context totals.
            total_intents = int(
                await session.scalar(select(func.count()).select_from(Intent).where(Intent.engagement_id == engagement_id)) or 0
            )
            queued_intents = int(
                await session.scalar(select(func.count()).select_from(Intent).where(Intent.engagement_id == engagement_id, Intent.status == "queued")) or 0
            )
            running_intents = int(
                await session.scalar(select(func.count()).select_from(Intent).where(Intent.engagement_id == engagement_id, Intent.status == "running")) or 0
            )
            completed_intents = int(
                await session.scalar(select(func.count()).select_from(Intent).where(Intent.engagement_id == engagement_id, Intent.status == "completed")) or 0
            )

            cov = await coverage(session, engagement_id)
            cov_summary = {
                "tested": int(cov.get("tested_count") or 0),
                "total": int(cov.get("in_scope_total") or 0),
                "pct": float(cov.get("coverage_pct") or 0.0),
                "in_scope_total": int(cov.get("in_scope_total") or 0),
                "untested_count": int(cov.get("untested_count") or 0),
                "in_progress_count": int(cov.get("in_progress_count") or 0),
            }
            untested_assets = [
                {"id": item.get("asset_id"), "node_type": item.get("node_type"), "value": item.get("value")}
                for item in (cov.get("assets") or [])
                if item.get("state") == "untested"
            ][:10]

            failed_rows = list(
                (
                    await session.execute(
                        select(Intent.instruction)
                        .where(Intent.engagement_id == engagement_id, Intent.status.in_(("failed", "interrupted")))
                        .order_by(Intent.created_at.desc())
                        .limit(10)
                    )
                ).scalars().all()
            )

            return {
                "objective": str(eng.objective or eng.name or "")[:2000],
                "rules_of_engagement": str(eng.rules_of_engagement or "")[:2000],
                "mode": mode or eng.mode or "guided",
                "emergency_stop": bool(emergency_stop),
                "scope_summary": scope_summary,
                "goals": [
                    {
                        "id": g.id,
                        "title": g.title,
                        "status": g.status,
                        "priority": int(g.priority or 5),
                        "parent_id": g.parent_id,
                        "completion_criteria": g.completion_criteria if isinstance(g.completion_criteria, (list, dict)) else list(g.completion_criteria or []),
                    }
                    for g in goals
                ],
                "task_plans": [
                    {
                        "step_key": p.step_key,
                        "position": int(p.position or 0),
                        "title": p.title,
                        "status": p.status,
                        "depends_on_keys": list(p.depends_on_keys or []),
                        "intent_id": p.intent_id,
                    }
                    for p in plans
                ],
                "facts": [
                    {
                        "id": f.id,
                        "statement": str(f.statement or "")[:300],
                        "summary": f.summary,
                        "asset_ids": f_asset_map.get(f.id, []),
                    }
                    for f in facts
                ],
                "fact_count_total": fact_count_total,
                "verified_findings": [
                    {
                        "id": f.id,
                        "title": f.title,
                        "severity": f.severity,
                        "asset_ids": f_asset_map.get(f.id, []),
                        "evidence_ids": f_ev_map.get(f.id, []),
                    }
                    for f in verified
                ],
                "candidate_findings": [
                    {"id": f.id, "title": f.title, "severity": f.severity, "asset_ids": f_asset_map.get(f.id, [])}
                    for f in candidates
                ],
                "open_intents": [
                    {
                        "id": i.id,
                        "instruction": str(i.instruction or "")[:200],
                        "status": i.status,
                        "goal_id": i.goal_id,
                        "plan_step_key": i.plan_step_key,
                    }
                    for i in open_rows
                ],
                "open_intent_count": queued_intents,
                "running_intent_count": running_intents,
                "intents_total_count": total_intents,
                "completed_intent_count": completed_intents,
                "coverage": cov_summary,
                "untested_assets": untested_assets,
                "failed_patterns": [str(s or "")[:200] for s in failed_rows if s],
                "available_categories": list(AVAILABLE_TOOL_CATEGORIES),
                **(extra or {}),
            }

        ctx = await run_read_tx(self.session_factory, _q)
        max_chars = max(2000, int(token_budget or 12000) * 4)
        trim_order = ("failed_patterns", "candidate_findings", "facts", "untested_assets", "open_intents", "verified_findings")
        serialized = json.dumps(ctx, ensure_ascii=False, default=str, separators=(",", ":"))
        if len(serialized) > max_chars:
            ctx["context_truncated"] = True
            for key in trim_order:
                while len(serialized) > max_chars and ctx.get(key):
                    ctx[key] = ctx[key][: max(0, len(ctx[key]) - max(1, len(ctx[key]) // 3))]
                    serialized = json.dumps(ctx, ensure_ascii=False, default=str, separators=(",", ":"))
        return ctx

    async def build_context_json(
        self,
        engagement_id: str,
        *,
        token_budget: int = 12000,
        mode: str = "guided",
        emergency_stop: bool = False,
        extra: dict | None = None,
    ) -> str:
        ctx = await self.build_context(
            engagement_id,
            token_budget=token_budget,
            mode=mode,
            emergency_stop=emergency_stop,
            extra=extra,
        )
        return json.dumps(ctx, ensure_ascii=False, default=str, separators=(",", ":"))

    async def wake(
        self,
        engagement_id: str,
        *,
        reason: str = "graph_change",
        policy_center: Any = None,
        graph_change_seq: int = 0,
        last_wake_graph_change_seq: int = 0,
        force_llm: bool = False,
        task_config: dict | None = None,
        cancel_event: Any = None,
    ) -> dict[str, Any]:
        """Run one planner wake cycle; never raises on parse/LLM error (budget raises)."""
        async def _pre(session: AsyncSession) -> dict[str, Any]:
            eng = await session.get(Engagement, engagement_id)
            if eng is None:
                return {"missing": True}
            base_prompt, rc = await _role_prompt(session, "planner")
            extra_cfg = dict(rc.extra or {}) if rc is not None else {}
            plans = list(
                (await session.execute(select(TaskPlan).where(TaskPlan.engagement_id == engagement_id))).scalars().all()
            )
            done_keys = {p.step_key for p in plans if p.status == "done"}
            has_unblocked_pending = any(
                p.status == "pending" and set(p.depends_on_keys or []).issubset(done_keys) for p in plans
            )
            open_count = int(
                await session.scalar(select(func.count()).select_from(Intent).where(Intent.engagement_id == engagement_id, Intent.status == "queued"))
                or 0
            )
            running_count = int(
                await session.scalar(select(func.count()).select_from(Intent).where(Intent.engagement_id == engagement_id, Intent.status == "running"))
                or 0
            )
            unproven_root_exists = bool(
                (
                    await session.execute(
                        select(Goal.id).where(
                            Goal.engagement_id == engagement_id,
                            Goal.parent_id.is_(None),
                            Goal.status.notin_(("proven", "retracted")),
                        ).limit(1)
                    )
                ).first()
            )
            root_total = int(
                await session.scalar(
                    select(func.count()).select_from(Goal).where(
                        Goal.engagement_id == engagement_id, Goal.parent_id.is_(None), Goal.status != "retracted"
                    )
                )
                or 0
            )
            return {
                "missing": False,
                "config": dict(eng.config_json or {}),
                "mode": eng.mode or "guided",
                "concurrency": int(eng.concurrency or 3),
                "scope_json": dict(eng.scope_json or {}),
                "base_prompt": base_prompt,
                "max_tokens": extra_cfg.get("max_tokens") if isinstance(extra_cfg.get("max_tokens"), int) else None,
                "temperature": rc.temperature if rc is not None and rc.temperature is not None else None,
                "open_count": open_count,
                "running_count": running_count,
                "has_unblocked_pending_steps": has_unblocked_pending,
                "all_root_goals_proven": root_total > 0 and not unproven_root_exists,
            }

        pre = await run_read_tx(self.session_factory, _pre)
        if pre.get("missing"):
            return {
                "emitted_intents": 0,
                "rejected_intents": 0,
                "llm_called": False,
                "skipped": True,
                "wake_suppressed": True,
                "intent_ids": [],
                "proven_goal_ids": [],
                "all_root_goals_proven": False,
                "error": "task not found",
            }

        cfg = dict(pre["config"])
        if isinstance(task_config, dict):
            for k, v in task_config.items():
                if k != "role_bindings":
                    cfg[k] = v

        if (
            not force_llm
            and reason != "operator"
            and graph_change_seq == last_wake_graph_change_seq
            and (pre["open_count"] + pre["running_count"]) > 0
            and pre["has_unblocked_pending_steps"]
        ):
            think_msg = "wake suppressed: no graph change and open intents active"

            async def _emit_suppressed(session: AsyncSession) -> None:
                await record_event(
                    session,
                    "planner.wake",
                    engagement_id=engagement_id,
                    payload={
                        "wake_reason": reason,
                        "emitted_intents": 0,
                        "rejected_intents": 0,
                        "llm_called": False,
                        "wake_suppressed": True,
                        "think_summary": think_msg,
                    },
                )

            await run_write_tx(self.session_factory, _emit_suppressed)
            return {
                "emitted_intents": 0,
                "rejected_intents": 0,
                "llm_called": False,
                "skipped": True,
                "wake_suppressed": True,
                "think_summary": think_msg,
                "intent_ids": [],
                "proven_goal_ids": [],
                "all_root_goals_proven": pre["all_root_goals_proven"],
            }

        token_budget_cfg = int(cfg.get("planner_context_token_budget", 12000) or 12000)
        max_new = max(1, min(20, int(cfg.get("max_new_intents_per_wake", 4) or 4)))
        default_max_open = max(8, 4 * int(pre["concurrency"] or 3))
        max_open = max(1, int(cfg.get("max_open_intents", default_max_open) or default_max_open))
        emergency_flag = bool(policy_center.emergency_stop) if policy_center is not None else False

        ctx = await self.build_context(
            engagement_id,
            token_budget=token_budget_cfg,
            mode=pre["mode"],
            emergency_stop=emergency_flag,
        )
        ctx_json = json.dumps(ctx, ensure_ascii=False, default=str, separators=(",", ":"))

        system_prompt = (
            pre["base_prompt"]
            + "\n\nRequired output JSON schema (return ONLY JSON with these exact top-level keys): "
            + json.dumps(PLANNER_SCHEMA_HINT)
            + f"\nEmit at most {max_new} new intents in emit_intents. "
            + "Use ONLY goal IDs from context.goals, asset IDs from task assets, and fact IDs from context.facts. "
            + "Never target out-of-scope hosts. Do not wrap JSON in markdown or prose."
        )
        messages = [{"role": "user", "content": ctx_json}]
        temperature = float(pre["temperature"]) if pre.get("temperature") is not None else None
        max_tokens = pre["max_tokens"]

        raw_text = ""
        output: PlannerOutput | None = None
        last_parse_err = ""

        for attempt in range(2):
            if cancel_event is not None and cancel_event.is_set():
                return self._cancelled_summary()
            try:
                result = await self.pool.complete(
                    role="planner",
                    system_prompt=system_prompt,
                    messages=messages,
                    engagement_id=engagement_id,
                    max_tokens=max_tokens,
                    temperature=temperature,
                    task_config=task_config or cfg,
                    cancel_event=cancel_event,
                )
                raw_text = str(getattr(result, "content", "") or "")
            except UsageLimitExceeded:
                raise
            except Exception as exc:
                if type(exc).__name__ == "UsageLimitExceeded":
                    raise
                if cancel_event is not None and cancel_event.is_set():
                    return self._cancelled_summary()
                err_short = redact_text(str(exc))[:300] or type(exc).__name__
                await self._emit_error_wake(engagement_id, reason, f"llm_error: {err_short}", llm_called=True)
                return {
                    "emitted_intents": 0,
                    "rejected_intents": 0,
                    "llm_called": True,
                    "skipped": False,
                    "intent_ids": [],
                    "proven_goal_ids": [],
                    "error": f"llm_error: {err_short}",
                    "llm_error": err_short,
                    "all_root_goals_proven": False,
                }

            try:
                output = parse_planner_output(raw_text, max_new_intents_per_wake=max_new)
                break
            except ValueError as exc:
                last_parse_err = redact_text(str(exc))[:300]
                output = None
                if attempt == 0:
                    messages = [
                        {"role": "user", "content": ctx_json},
                        {"role": "assistant", "content": raw_text},
                        {
                            "role": "user",
                            "content": (
                                f"Validation failed: {last_parse_err}. Return ONLY valid JSON matching this exact schema: "
                                f"{json.dumps(PLANNER_SCHEMA_HINT)}"
                            ),
                        },
                    ]

        if output is None:
            err_summary = f"invalid planner output after retry: {last_parse_err[:120]}"
            await self._emit_error_wake(engagement_id, reason, "invalid planner output after retry", llm_called=True, detail=err_summary)
            return {
                "emitted_intents": 0,
                "rejected_intents": 0,
                "llm_called": True,
                "skipped": False,
                "intent_ids": [],
                "proven_goal_ids": [],
                "error": "invalid planner output after retry",
                "error_detail": err_summary,
                "all_root_goals_proven": False,
            }

        scope_for_check = policy_center.scope if policy_center is not None else EngagementScope.from_dict(pre["scope_json"])

        async def _apply(session: AsyncSession) -> dict[str, Any]:
            plan_rows = list(
                (
                    await session.execute(
                        select(TaskPlan).where(TaskPlan.engagement_id == engagement_id).order_by(TaskPlan.position.asc())
                    )
                ).scalars().all()
            )
            plan_map: dict[str, TaskPlan] = {p.step_key: p for p in plan_rows}
            goals = list(
                (
                    await session.execute(
                        select(Goal)
                        .where(Goal.engagement_id == engagement_id, Goal.status != "retracted")
                        .order_by(Goal.parent_id.is_not(None), Goal.position.asc(), Goal.priority.desc())
                    )
                ).scalars().all()
            )
            goal_map: dict[str, Goal] = {g.id: g for g in goals}

            fact_ref_ids: set[str] = set()
            asset_ref_ids: set[str] = set()
            ev_ref_ids: set[str] = set()
            find_ref_ids: set[str] = set()
            for pu in output.plan_updates:
                fact_ref_ids.update(pu.evidence_fact_ids or [])
            for ei in output.emit_intents:
                fact_ref_ids.update(ei.depends_on_fact_ids or [])
                asset_ref_ids.update(ei.asset_ids or [])
            for pg in output.prove_goals:
                ev_ref_ids.update(pg.evidence_ids or [])
                find_ref_ids.update(pg.finding_ids or [])

            valid_fact_ids: set[str] = set()
            if fact_ref_ids:
                valid_fact_ids = set(
                    (await session.execute(select(Fact.id).where(Fact.engagement_id == engagement_id, Fact.retracted_at.is_(None), Fact.id.in_(fact_ref_ids)))).scalars().all()
                )
            anchored_asset_ids: set[str] = set()
            if asset_ref_ids:
                anchored_asset_ids = set(
                    (
                        await session.execute(
                            select(AssetNode.id)
                            .join(EngagementAsset, EngagementAsset.asset_node_id == AssetNode.id)
                            .where(EngagementAsset.engagement_id == engagement_id, AssetNode.id.in_(asset_ref_ids))
                        )
                    ).scalars().all()
                )
            valid_ev_ids: set[str] = set()
            if ev_ref_ids:
                valid_ev_ids = set(
                    (await session.execute(select(Evidence.id).where(Evidence.engagement_id == engagement_id, Evidence.id.in_(ev_ref_ids)))).scalars().all()
                )
            finding_status: dict[str, str] = {}
            if find_ref_ids:
                for fid, st in (await session.execute(select(Finding.id, Finding.status).where(Finding.engagement_id == engagement_id, Finding.id.in_(find_ref_ids)))).all():
                    finding_status[str(fid)] = str(st)

            open_rows = list(
                (await session.execute(select(Intent.instruction, Intent.goal_id, Intent.status).where(Intent.engagement_id == engagement_id, Intent.status.in_(("queued", "running"))))).all()
            )
            open_tuples = {(str(r[0]).strip(), r[1]) for r in open_rows}
            current_open = sum(1 for r in open_rows if r[2] in ("queued", "running"))

            rejected: list[str] = []
            rejected_details: list[dict[str, Any]] = []
            intent_rejected_count = 0
            item_rejections: list[str] = []

            def _reject(reason_code: str, detail: str = "") -> None:
                rejected.append(reason_code)
                rejected_details.append({"reason": reason_code, "detail": detail[:200]})

            max_next_pos = max((int(p.position or 0) for p in plan_rows), default=0) + 1
            for pu in output.plan_updates:
                if pu.action == "upsert_step":
                    row = plan_map.get(pu.step_key)
                    if row is None:
                        row = TaskPlan(
                            id=str(uuid.uuid4()),
                            engagement_id=engagement_id,
                            step_key=pu.step_key,
                            position=pu.position if pu.position is not None else max_next_pos,
                            title=pu.title or f"Step {pu.step_key}",
                            status=pu.status or "pending",
                            depends_on_keys=list(pu.depends_on_keys or []),
                            completed_fact_ids=[],
                        )
                        max_next_pos = max(max_next_pos, int(row.position)) + 1
                        session.add(row)
                        await session.flush()
                        plan_map[pu.step_key] = row
                    else:
                        if pu.position is not None:
                            row.position = int(pu.position)
                        if pu.title:
                            row.title = pu.title
                        if pu.status:
                            row.status = pu.status
                        if pu.depends_on_keys is not None:
                            row.depends_on_keys = list(pu.depends_on_keys)
                    if pu.evidence_fact_ids is not None:
                        row.completed_fact_ids = [fid for fid in pu.evidence_fact_ids if fid in valid_fact_ids]
                    row.updated_at = datetime.now(timezone.utc)
                    await record_event(
                        session,
                        "plan.updated",
                        engagement_id=engagement_id,
                        payload={"step_key": row.step_key, "status": row.status, "title": row.title},
                    )
                elif pu.action == "mark_status":
                    row = plan_map.get(pu.step_key)
                    if row is None:
                        item_rejections.append(f"unknown_plan_step:{pu.step_key}")
                        _reject("unknown_plan_step", pu.step_key)
                        continue
                    if pu.status:
                        row.status = pu.status
                    if pu.title:
                        row.title = pu.title
                    if pu.position is not None:
                        row.position = int(pu.position)
                    if pu.evidence_fact_ids is not None:
                        row.completed_fact_ids = [fid for fid in pu.evidence_fact_ids if fid in valid_fact_ids]
                    row.updated_at = datetime.now(timezone.utc)
                    await record_event(
                        session,
                        "plan.updated",
                        engagement_id=engagement_id,
                        payload={"step_key": row.step_key, "status": row.status, "title": row.title},
                    )

            proven_goal_ids: list[str] = []
            now = datetime.now(timezone.utc)
            for pg in output.prove_goals:
                goal = goal_map.get(pg.goal_id)
                if goal is None or goal.status == "retracted":
                    _reject("invalid_goal_id", pg.goal_id)
                    continue
                if goal.status == "proven":
                    if goal.id not in proven_goal_ids:
                        proven_goal_ids.append(goal.id)
                    continue

                verified_fids = [fid for fid in (pg.finding_ids or []) if finding_status.get(fid) == "verified"]
                title_hay = (f"{goal.title or ''} " + json.dumps(goal.completion_criteria or [], default=str)).lower()
                has_vuln_kw = any(kw in title_hay for kw in VULN_GOAL_KEYWORDS)

                if verified_fids:
                    resolved_ev = list(dict.fromkeys(pg.evidence_ids or []))
                    if any(eid_row not in valid_ev_ids for eid_row in resolved_ev):
                        _reject("invalid_or_cross_engagement_evidence", goal.id)
                        continue
                    if not resolved_ev:
                        vfid = verified_fids[0]
                        auto_ev = list(
                            (
                                await session.execute(
                                    select(Evidence.id)
                                    .outerjoin(FindingEvidence, FindingEvidence.evidence_id == Evidence.id)
                                    .where(
                                        or_(FindingEvidence.finding_id == vfid, Evidence.finding_id == vfid),
                                        Evidence.engagement_id == engagement_id,
                                    )
                                )
                            ).scalars().all()
                        )
                        resolved_ev = list(dict.fromkeys(str(x) for x in auto_ev))
                    if not resolved_ev:
                        _reject("finding_missing_evidence", goal.id)
                        continue

                    goal.status = "proven"
                    goal.proven_at = now
                    goal.proven_by = {
                        "finding_ids": list(pg.finding_ids or []),
                        "evidence_ids": resolved_ev,
                        "actor": "planner",
                    }
                    await session.flush()
                    await link_lineage(session, engagement_id, "finding", verified_fids[0], "goal", goal.id, "proves")
                    await record_event(
                        session,
                        "goal.proven",
                        engagement_id=engagement_id,
                        payload={"goal_id": goal.id, "title": goal.title, "status": "proven", "parent_id": goal.parent_id},
                    )
                    proven_goal_ids.append(goal.id)
                    continue

                if has_vuln_kw:
                    _reject("verified_finding_required", goal.id)
                    continue
                resolved_ev = list(dict.fromkeys(pg.evidence_ids or []))
                if any(eid_row not in valid_ev_ids for eid_row in resolved_ev):
                    _reject("invalid_or_cross_engagement_evidence", goal.id)
                    continue
                anchoring_fact_ids = list(
                    dict.fromkeys(
                        str(x)
                        for x in (
                            await session.execute(
                                select(Fact.id)
                                .join(FactAsset, FactAsset.fact_id == Fact.id)
                                .join(
                                    EngagementAsset,
                                    and_(
                                        EngagementAsset.asset_node_id == FactAsset.asset_node_id,
                                        EngagementAsset.engagement_id == engagement_id,
                                        EngagementAsset.in_scope.is_(True),
                                    ),
                                )
                                .where(Fact.engagement_id == engagement_id, Fact.retracted_at.is_(None))
                                .distinct()
                            )
                        ).scalars().all()
                    )
                )
                if len(anchoring_fact_ids) < 2:
                    _reject("insufficient_anchored_facts", goal.id)
                    continue

                goal.status = "proven"
                goal.proven_at = now
                goal.proven_by = {
                    "finding_ids": list(pg.finding_ids or []),
                    "evidence_ids": resolved_ev,
                    "fact_ids": anchoring_fact_ids[:10],
                    "actor": "planner",
                }
                await session.flush()
                for fid in anchoring_fact_ids[:3]:
                    await link_lineage(session, engagement_id, "fact", fid, "goal", goal.id, "proves")
                await record_event(
                    session,
                    "goal.proven",
                    engagement_id=engagement_id,
                    payload={"goal_id": goal.id, "title": goal.title, "status": "proven", "parent_id": goal.parent_id},
                )
                proven_goal_ids.append(goal.id)

            root_goal_ids_unproven = [g.id for g in goals if g.parent_id is None and g.status != "proven"]
            fallback_goal_id = root_goal_ids_unproven[0] if root_goal_ids_unproven else None

            emitted_ids: list[str] = []
            batch_seen: set[tuple[str, str | None]] = set()
            for ei in output.emit_intents[:max_new]:
                instruction = ei.instruction.strip()[:4000]
                before_rejected_len = len(rejected)

                goal_id = ei.goal_id
                if goal_id is not None and goal_id not in goal_map:
                    _reject("invalid_goal_id", goal_id)
                if len(rejected) == before_rejected_len:
                    if goal_id is None:
                        goal_id = fallback_goal_id
                    tup = (instruction, goal_id)
                    if not instruction:
                        _reject("empty_instruction")
                    elif tup in open_tuples or tup in batch_seen:
                        _reject("duplicate_open_instruction", instruction[:80])

                if len(rejected) == before_rejected_len and ei.asset_ids:
                    if any(aid not in anchored_asset_ids for aid in ei.asset_ids):
                        _reject("invalid_or_cross_engagement_asset", instruction[:80])

                if len(rejected) == before_rejected_len and policy_center is not None and policy_center.emergency_stop:
                    _reject("emergency_stop_active")

                if len(rejected) == before_rejected_len and instruction:
                    targets = extract_explicit_targets(instruction)
                    if targets:
                        bad_targets = []
                        for t in targets:
                            try:
                                ok_scope = bool(scope_for_check.allows(t))
                            except Exception:
                                ok_scope = False
                            if not ok_scope:
                                bad_targets.append(t)
                        if bad_targets:
                            _reject("out_of_scope_target", ",".join(bad_targets)[:150])

                if len(rejected) == before_rejected_len and ei.plan_step_key:
                    step = plan_map.get(ei.plan_step_key)
                    if step is None:
                        _reject("unknown_plan_step", ei.plan_step_key)
                    else:
                        deps = set(step.depends_on_keys or [])
                        done_keys = {k for k, p in plan_map.items() if p.status == "done"}
                        if not deps.issubset(done_keys):
                            _reject("plan_dependency_unmet", f"{ei.plan_step_key}: {sorted(deps - done_keys)}")

                if len(rejected) == before_rejected_len and ei.depends_on_fact_ids:
                    if any(fid not in valid_fact_ids for fid in ei.depends_on_fact_ids):
                        _reject("depends_on_facts_missing", instruction[:80])

                if len(rejected) == before_rejected_len and (current_open + len(emitted_ids)) >= max_open:
                    _reject("open_cap_reached", instruction[:80])

                if len(rejected) != before_rejected_len:
                    intent_rejected_count += 1
                    continue

                tags_cats = [str(x).lower() for x in (list(ei.skill_tags or []) + list(ei.allowed_mcp_categories or []))]
                is_high_impact = any(
                    t in HIGH_IMPACT_TAGS or CATEGORY_POLICY_CLASS.get(t) == "high_impact" for t in tags_cats
                )
                default_attempts = 1 if is_high_impact else 2
                if "default_max_attempts" in cfg:
                    try:
                        default_attempts = max(1, min(5, int(cfg["default_max_attempts"])))
                    except (TypeError, ValueError):
                        pass

                intent = Intent(
                    id=str(uuid.uuid4()),
                    engagement_id=engagement_id,
                    goal_id=goal_id,
                    instruction=instruction,
                    status="queued",
                    priority=int(ei.priority),
                    attempts=0,
                    max_attempts=default_attempts,
                    skill_tags=list(ei.skill_tags or []),
                    allowed_mcp_categories=list(ei.allowed_mcp_categories or []),
                    plan_step_key=ei.plan_step_key,
                    metadata_json={"depends_on_fact_ids": list(ei.depends_on_fact_ids or []), "source": "planner"},
                    correlation_id=str(uuid.uuid4()),
                    state_version=0,
                )
                session.add(intent)
                await session.flush()

                for aid in list(dict.fromkeys(ei.asset_ids or [])):
                    await session.execute(
                        sqlite_insert(IntentAsset).values(intent_id=intent.id, asset_node_id=aid).on_conflict_do_nothing()
                    )
                if goal_id and goal_id in goal_map:
                    await link_lineage(session, engagement_id, "goal", goal_id, "intent", intent.id, "spawns")
                for fid in list(dict.fromkeys(ei.depends_on_fact_ids or [])):
                    await link_lineage(session, engagement_id, "fact", fid, "intent", intent.id, "derived_from")

                if ei.plan_step_key and ei.plan_step_key in plan_map:
                    step_row = plan_map[ei.plan_step_key]
                    step_row.intent_id = intent.id
                    if step_row.status == "pending":
                        step_row.status = "in_progress"

                await record_event(
                    session,
                    "intent.enqueued",
                    engagement_id=engagement_id,
                    payload={
                        "intent_id": intent.id,
                        "instruction": instruction[:200],
                        "priority": intent.priority,
                        "goal_id": goal_id,
                    },
                )
                emitted_ids.append(intent.id)
                batch_seen.add((instruction, goal_id))
                open_tuples.add((instruction, goal_id))

            root_goals_now = [g for g in goals if g.parent_id is None and g.status != "retracted"]
            all_root_proven_now = len(root_goals_now) > 0 and all(g.status == "proven" for g in root_goals_now)
            emergency_now = bool(policy_center.emergency_stop) if policy_center is not None else False

            await record_event(
                session,
                "planner.wake",
                engagement_id=engagement_id,
                payload={
                    "wake_reason": reason,
                    "emitted_intents": len(emitted_ids),
                    "intent_ids": emitted_ids[:20],
                    "rejected_intents": intent_rejected_count,
                    "rejected": rejected[:30],
                    "rejected_details": rejected_details[:20],
                    "llm_called": True,
                    "think_summary": output.think_summary[:300],
                    "item_errors": list(output.item_errors or [])[:10],
                    "item_rejections": item_rejections[:10],
                    "proven_goal_ids": proven_goal_ids,
                    "emergency_stop": emergency_now,
                    "all_root_goals_proven": all_root_proven_now,
                },
            )
            return {
                "emitted_intents": len(emitted_ids),
                "rejected_intents": intent_rejected_count,
                "rejected": rejected,
                "rejected_details": rejected_details,
                "item_errors": list(output.item_errors or []),
                "item_rejections": item_rejections,
                "llm_called": True,
                "skipped": False,
                "think_summary": output.think_summary,
                "intent_ids": emitted_ids,
                "proven_goal_ids": proven_goal_ids,
                "all_root_goals_proven": all_root_proven_now,
                "emergency_stop": emergency_now,
            }

        summary = await run_write_tx(self.session_factory, _apply)

        if summary["emitted_intents"] > 0 and self.on_intents_enqueued is not None:
            try:
                await _maybe_call(self.on_intents_enqueued)
            except Exception:
                logger.warning("on_intents_enqueued callback failed", exc_info=True)

        if summary["all_root_goals_proven"] and self.on_all_root_goals_proven is not None:
            try:
                await _maybe_call(self.on_all_root_goals_proven)
            except Exception:
                logger.warning("on_all_root_goals_proven callback failed", exc_info=True)

        return summary

    @staticmethod
    def _cancelled_summary() -> dict[str, Any]:
        return {
            "emitted_intents": 0,
            "rejected_intents": 0,
            "llm_called": False,
            "skipped": True,
            "cancelled": True,
            "intent_ids": [],
            "proven_goal_ids": [],
            "all_root_goals_proven": False,
        }

    async def _emit_error_wake(
        self,
        engagement_id: str,
        reason: str,
        error_msg: str,
        *,
        llm_called: bool = True,
        detail: str = "",
    ) -> None:
        async def _w(session: AsyncSession) -> None:
            await record_event(
                session,
                "planner.wake",
                engagement_id=engagement_id,
                payload={
                    "wake_reason": reason,
                    "emitted_intents": 0,
                    "rejected_intents": 0,
                    "llm_called": llm_called,
                    "think_summary": error_msg[:200],
                    "error": error_msg[:300],
                    "error_detail": (detail or error_msg)[:400],
                },
            )

        try:
            await run_write_tx(self.session_factory, _w)
        except Exception:
            logger.warning("failed to emit planner error wake event", exc_info=True)


__all__ = [
    "EmitIntent",
    "PLANNER_SCHEMA_HINT",
    "PlanUpdate",
    "Planner",
    "PlannerOutput",
    "ProveGoal",
    "build_context_json",
    "extract_explicit_targets",
    "parse_planner_output",
]


def build_context_json(ctx: dict[str, Any]) -> str:
    """Serialize planner context dict as pure JSON string (no prose wrapper)."""
    return json.dumps(ctx, ensure_ascii=False, default=str, separators=(",", ":"))
