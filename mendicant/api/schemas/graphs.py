"""Pydantic request schemas for Track 2 graph routers."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


class GoalCreate(BaseModel):
    title: str = Field(min_length=1, max_length=512)
    description: str | None = None
    completion_criteria: list[str] | dict[str, Any] | None = None
    priority: int = Field(default=5, ge=1, le=10)
    parent_id: str | None = None
    position: int = 0


class GoalPatch(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=512)
    description: str | None = None
    completion_criteria: list[str] | dict[str, Any] | None = None
    status: Literal["active", "paused", "retracted", "in_progress", "proven"] | None = None
    retract_open_intents: bool = False


class GoalProve(BaseModel):
    evidence_ids: list[str] = Field(default_factory=list)
    finding_ids: list[str] | None = None


class PlanPatch(BaseModel):
    status: Literal["pending", "in_progress", "done", "blocked", "skipped"] | None = None
    position: int | None = None
    title: str | None = Field(default=None, min_length=1, max_length=300)
    depends_on_keys: list[str] | None = None


class IntentCreate(BaseModel):
    instruction: str = Field(min_length=1, max_length=4000)
    priority: int = 5
    asset_ids: list[str] = Field(default_factory=list)
    allowed_mcp_categories: list[str] = Field(default_factory=list)
    skill_tags: list[str] = Field(default_factory=list)
    goal_id: str | None = None


class FactCreate(BaseModel):
    statement: str = Field(min_length=1, max_length=4000)
    summary: str | None = None
    asset_ids: list[str] = Field(default_factory=list)
    source_intent_id: str | None = None


class ReasonBody(BaseModel):
    reason: str = ""
