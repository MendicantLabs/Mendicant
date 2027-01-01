"""GoalDecomposer: LLM goal DAG decomposition with caps, retry, and fallback."""

from __future__ import annotations

import json
import logging
import uuid
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from mendicant.db.models import Engagement, Goal, RoleConfig
from mendicant.db.tx import run_read_tx, run_write_tx
from mendicant.events.outbox import record_event
from mendicant.graphs.exploration import link_lineage
from mendicant.llm.prompts import get_default_prompt
from mendicant.llm.types import UsageLimitExceeded
from mendicant.security.redaction import redact_text

logger = logging.getLogger(__name__)

FALLBACK_PHASE_TITLES: list[str] = [
    "Enumerate in-scope targets and services",
    "Assess exposed web and API surfaces within scope",
    "Validate findings with reproducible evidence",
]

MAX_COMPLETION_CRITERIA = 10
MAX_CRITERION_CHARS = 500

GOAL_SCHEMA_JSON: dict[str, Any] = {
    "type": "object",
    "properties": {
        "goals": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "description": {"type": "string"},
                    "completion_criteria": {"type": "array", "items": {"type": "string"}},
                    "priority": {"type": "integer", "minimum": 1, "maximum": 10},
                    "subgoals": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "title": {"type": "string"},
                                "description": {"type": "string"},
                                "completion_criteria": {"type": "array", "items": {"type": "string"}},
                                "priority": {"type": "integer", "minimum": 1, "maximum": 10},
                                "subgoals": {"type": "array", "items": {}},
                            },
                            "required": ["title"],
                        },
                    },
                },
                "required": ["title"],
            },
        }
    },
    "required": ["goals"],
}


class GoalItem(BaseModel):
    """One goal node in decomposer output; depth is enforced by code/pre-cleaning."""

    model_config = ConfigDict(extra="ignore")

    title: str
    description: str = ""
    completion_criteria: list[str] = Field(default_factory=list)
    priority: int = 5
    subgoals: list[GoalItem] = Field(default_factory=list)

    @field_validator("title", mode="before")
    @classmethod
    def _clean_title(cls, v: Any) -> str:
        if not isinstance(v, str) or not v.strip():
            raise ValueError("goal title must be a non-empty string")
        return v.strip()[:200]

    @field_validator("description", mode="before")
    @classmethod
    def _clean_description(cls, v: Any) -> str:
        if v is None:
            return ""
        if not isinstance(v, str):
            return str(v)
        return v.strip()[:2000]

    @field_validator("completion_criteria", mode="before")
    @classmethod
    def _clean_criteria(cls, v: Any) -> list[str]:
        if v is None:
            return []
        if not isinstance(v, list):
            raise ValueError("completion_criteria must be an array of strings")
        out: list[str] = []
        for item in v:
            if item is None:
                continue
            s = str(item).strip()[:MAX_CRITERION_CHARS]
            if s:
                out.append(s)
            if len(out) >= MAX_COMPLETION_CRITERIA:
                break
        return out

    @field_validator("priority", mode="before")
    @classmethod
    def _clean_priority(cls, v: Any) -> int:
        if v is None or isinstance(v, bool):
            return 5
        try:
            n = int(v)
        except (TypeError, ValueError):
            return 5
        return max(1, min(10, n))


GoalItem.model_rebuild()


def _preclean_raw_goal(raw: Any, *, depth: int = 1) -> dict[str, Any]:
    """Trim subgoal depth to max 2 before Pydantic validation."""
    if not isinstance(raw, dict):
        raise ValueError("each goal item must be a JSON object")
    item: dict[str, Any] = dict(raw)
    subs = item.get("subgoals")
    if depth >= 2 or not isinstance(subs, list):
        item["subgoals"] = []
    else:
        item["subgoals"] = [_preclean_raw_goal(s, depth=depth + 1) for s in subs]
    return item


def _parse_goals_payload(text: str) -> list[GoalItem]:
    from mendicant.engine.json_utils import extract_json_object

    obj = extract_json_object(text)
    raw_goals = obj.get("goals")
    if raw_goals is None and "title" in obj:
        raw_goals = [obj]
    if not isinstance(raw_goals, list):
        raise ValueError("planner/decomposer JSON requires a 'goals' array")
    precleaned = [_preclean_raw_goal(g, depth=1) for g in raw_goals]
    try:
        validated = [GoalItem.model_validate(item) for item in precleaned]
    except ValidationError as exc:
        raise ValueError(f"goal schema validation failed: {exc}") from exc
    return validated


async def _role_config_row(session: AsyncSession, role: str) -> RoleConfig | None:
    return await session.get(RoleConfig, role)


async def _role_prompt(session: AsyncSession, role: str) -> str:
    row = await _role_config_row(session, role)
    if row is not None and isinstance(row.system_prompt, str) and row.system_prompt.strip():
        return row.system_prompt
    return get_default_prompt(role)


def _fallback_items(objective: str) -> list[GoalItem]:
    root_title = (objective or "").strip()[:200] or "Authorized security assessment"
    root = GoalItem(
        title=root_title,
        description="Deterministic assessment root goal derived from task objective and authorized scope.",
        completion_criteria=[
            "In-scope targets enumerated and anchored as asset nodes",
            "Assessment outcomes supported by anchored facts or verified findings",
        ],
        priority=7,
        subgoals=[
            GoalItem(
                title=title,
                description=f"Complete scoped phase: {title}.",
                completion_criteria=[f"Record verifiable facts for phase: {title[:80]}"],
                priority=5,
            )
            for title in FALLBACK_PHASE_TITLES
        ],
    )
    return [root]


class GoalDecomposer:
    """Decompose an engagement objective into a bounded two-level Goal DAG."""

    def __init__(
        self,
        pool: Any,
        session_factory: Any,
        *,
        max_goals_top: int = 10,
        max_total_goals: int = 40,
    ) -> None:
        self.pool = pool
        self.session_factory = session_factory
        self.max_goals_top = max(1, int(max_goals_top))
        self.max_total_goals = max(1, int(max_total_goals))

    async def _existing_goals(self, engagement_id: str, *, roots_only: bool = False) -> list[Goal]:
        async def _q(session: AsyncSession) -> list[Goal]:
            conds = [Goal.engagement_id == engagement_id, Goal.status != "retracted"]
            if roots_only:
                conds.append(Goal.parent_id.is_(None))
            rows = list(
                (
                    await session.execute(
                        select(Goal).where(*conds).order_by(Goal.position.asc(), Goal.created_at.asc())
                    )
                ).scalars().all()
            )
            for g in rows:
                _ = (g.id, g.title, g.status, g.parent_id, g.completion_criteria, g.priority, g.position)
            return rows

        return await run_read_tx(self.session_factory, _q)

    async def ensure_goals(
        self,
        engagement_id: str,
        *,
        force: bool = False,
        task_config: dict | None = None,
        cancel_event: Any = None,
    ) -> list[Goal]:
        """Ensure goals exist for task; returns root Goal objects (detached)."""
        async def _load_eng(session: AsyncSession) -> tuple[Engagement | None, str, float | None, int | None]:
            eng = await session.get(Engagement, engagement_id)
            rc = await _role_config_row(session, "decomposer")
            prompt = (
                rc.system_prompt
                if rc is not None and rc.system_prompt and rc.system_prompt.strip()
                else get_default_prompt("decomposer")
            )
            temp = rc.temperature if rc is not None else None
            extra = dict(rc.extra or {}) if rc is not None else {}
            max_tok = extra.get("max_tokens")
            return eng, prompt, temp, (int(max_tok) if isinstance(max_tok, int) else None)

        eng, base_prompt, role_temp, role_max_tokens = await run_read_tx(self.session_factory, _load_eng)
        if eng is None:
            raise ValueError("task not found")

        if not force:
            existing_roots = await self._existing_goals(engagement_id, roots_only=True)
            if existing_roots:
                return existing_roots

        scope_dict = dict(eng.scope_json or {})
        config = dict(eng.config_json or {})
        merged_task_config = dict(config)
        if isinstance(task_config, dict):
            merged_task_config.update(task_config)

        explicit_notes = (
            config.get("explicit_out_of_scope_notes")
            or scope_dict.get("explicit_out_of_scope_notes")
            or config.get("out_of_scope_notes")
            or []
        )
        user_input = json.dumps(
            {
                "objective": (eng.objective or eng.name or "")[:4000],
                "rules_of_engagement": (eng.rules_of_engagement or "")[:4000],
                "allowed_networks": list(scope_dict.get("allowed_networks") or []),
                "allowed_domains": list(scope_dict.get("allowed_domains") or []),
                "denied_targets": list(scope_dict.get("denied_targets") or []),
                "allowed_ports": scope_dict.get("allowed_ports"),
                "explicit_out_of_scope_notes": explicit_notes if isinstance(explicit_notes, list) else [str(explicit_notes)],
                "available_tool_categories": [
                    "osint-recon",
                    "web-assessment",
                    "api-assessment",
                    "network-mapping",
                    "vulnerability-assessment",
                    "exploitation",
                ],
                "output_schema": GOAL_SCHEMA_JSON,
            },
            ensure_ascii=False,
            default=str,
        )
        system_prompt = (
            base_prompt
            + "\n\nReturn ONLY valid JSON matching schema: "
            + json.dumps(GOAL_SCHEMA_JSON)
            + "\nLimits: at most 10 root goals, max depth 2 (subgoals only, no grandchildren), max 40 total goals."
        )
        temperature = float(role_temp) if role_temp is not None else None

        raw_text = ""
        items: list[GoalItem] | None = None
        first_error: str = ""

        messages = [{"role": "user", "content": user_input}]
        for attempt in range(2):
            try:
                result = await self.pool.complete(
                    role="decomposer",
                    system_prompt=system_prompt,
                    messages=messages,
                    engagement_id=engagement_id,
                    max_tokens=role_max_tokens,
                    temperature=temperature,
                    task_config=merged_task_config,
                    cancel_event=cancel_event,
                )
                raw_text = str(getattr(result, "content", "") or "")
            except UsageLimitExceeded:
                raise
            except Exception as exc:
                if type(exc).__name__ == "UsageLimitExceeded":
                    raise
                raw_text = ""
                first_error = redact_text(str(exc))[:300] or type(exc).__name__
                items = None
                if attempt == 0:
                    continue
                break

            try:
                items = _parse_goals_payload(raw_text)
                if items:
                    break
                items = None
                first_error = "decomposer returned zero goals"
            except ValueError as exc:
                items = None
                first_error = redact_text(str(exc))[:300]

            if attempt == 0:
                messages = [
                    {"role": "user", "content": user_input},
                    {"role": "assistant", "content": raw_text},
                    {
                        "role": "user",
                        "content": (
                            f"Validation failed: {first_error}. Return ONLY valid JSON matching this exact schema: "
                            f"{json.dumps(GOAL_SCHEMA_JSON)}"
                        ),
                    },
                ]

        used_fallback = items is None or len(items) == 0
        if used_fallback:
            items = _fallback_items(eng.objective or eng.name or "")

        total_cap = max(1, self.max_total_goals)
        kept_roots = list(items[: min(self.max_goals_top, total_cap)])
        selected_subs: list[tuple[GoalItem, int]] = []
        for root_idx, root_item in enumerate(kept_roots):
            for sub_item in root_item.subgoals:
                if len(kept_roots) + len(selected_subs) >= self.max_total_goals:
                    break
                selected_subs.append((sub_item, root_idx))

        async def _persist(session: AsyncSession) -> list[Goal]:
            root_goals: list[Goal] = []
            for pos, item in enumerate(kept_roots):
                g = Goal(
                    id=str(uuid.uuid4()),
                    engagement_id=engagement_id,
                    parent_id=None,
                    title=item.title[:200],
                    description=item.description[:2000],
                    status="active",
                    completion_criteria=list(item.completion_criteria),
                    priority=int(item.priority),
                    position=pos,
                )
                session.add(g)
                root_goals.append(g)
            await session.flush()

            all_created: list[Goal] = list(root_goals)
            position = len(root_goals)
            for sub_item, root_idx in selected_subs:
                parent = root_goals[root_idx]
                sg = Goal(
                    id=str(uuid.uuid4()),
                    engagement_id=engagement_id,
                    parent_id=parent.id,
                    title=sub_item.title[:200],
                    description=sub_item.description[:2000],
                    status="active",
                    completion_criteria=list(sub_item.completion_criteria),
                    priority=int(sub_item.priority),
                    position=position,
                )
                position += 1
                session.add(sg)
                all_created.append(sg)
            await session.flush()

            for g in all_created:
                if g.parent_id is not None:
                    await link_lineage(session, engagement_id, "goal", g.parent_id, "goal", g.id, "spawns")
                await record_event(
                    session,
                    "goal.created",
                    engagement_id=engagement_id,
                    payload={
                        "goal_id": g.id,
                        "title": g.title,
                        "status": g.status,
                        "parent_id": g.parent_id,
                    },
                )

            if used_fallback:
                await record_event(
                    session,
                    "decomposer_fallback",
                    engagement_id=engagement_id,
                    payload={
                        "engagement_id": engagement_id,
                        "reason": (first_error or "decomposer output invalid")[:300],
                        "goal_count": len(all_created),
                    },
                )
            for g in all_created:
                _ = (
                    g.id,
                    g.title,
                    g.status,
                    g.parent_id,
                    g.description,
                    g.completion_criteria,
                    g.priority,
                    g.position,
                )
            return root_goals

        return await run_write_tx(self.session_factory, _persist)


__all__ = ["FALLBACK_PHASE_TITLES", "GOAL_SCHEMA_JSON", "GoalItem", "GoalDecomposer", "_role_prompt"]
