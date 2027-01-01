"""Pydantic request schemas for task engagement CRUD routes."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class TaskCreate(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: str = Field(min_length=1, max_length=200)
    objective: str | None = Field(default=None, max_length=5000)
    company: str = Field(default="", max_length=256)
    rules_of_engagement: str = Field(default="", max_length=50000)
    mode: Literal["recon", "guided", "auto"] = "guided"
    scope: dict[str, Any] = Field(default_factory=dict)
    concurrency: int = Field(default=4, ge=1, le=16)
    network_mode: Literal["bridge_egress", "proxy_only"] = "bridge_egress"
    autonomy_acknowledged: bool = False
    config: dict[str, Any] = Field(default_factory=dict)
    token_budget: int | None = Field(default=None, ge=0)
    cost_budget_usd: float | None = Field(default=None, ge=0)
    time_budget_s: int | None = Field(default=None, gt=0)
    client_request_id: str | None = None
    sandbox_image: str | None = Field(default=None, max_length=128)

    @field_validator("concurrency", mode="before")
    @classmethod
    def _reject_bool_concurrency(cls, value):
        if isinstance(value, bool):
            raise ValueError("concurrency must be an integer between 1 and 16, not a boolean")
        return value

    @field_validator("name")
    @classmethod
    def _clean_name(cls, value: str) -> str:
        text = value.strip()
        if not text:
            raise ValueError("name must not be blank")
        return text

    @field_validator("objective")
    @classmethod
    def _clean_objective(cls, value: str | None) -> str | None:
        if value is None:
            return None
        text = value.strip()
        if not text:
            raise ValueError("objective must not be blank")
        return text
