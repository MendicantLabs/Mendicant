"""Pydantic request schemas for approval routes."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel


class ApproveBody(BaseModel):
    edited_args: dict | None = None
    trust_scope: Literal["once", "session_tool", "session_command_prefix"] = "once"


class RejectBody(BaseModel):
    reason: str | None = None
