"""Pydantic request schemas for chat session and message routes."""

from __future__ import annotations

from pydantic import BaseModel, Field


class ChatSessionCreate(BaseModel):
    engagement_id: str | None = None
    title: str = Field(default="New chat", min_length=1, max_length=256)
    mode: str | None = None
    llm_profile_id: str | None = None
    autonomy_acknowledged: bool = False


class ChatSessionPatch(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=256)
    mode: str | None = None
    llm_profile_id: str | None = None
    archived: bool | None = None
    autonomy_acknowledged: bool | None = None


class ChatMessageCreate(BaseModel):
    content: str = Field(min_length=1, max_length=20000)
    image_artifact_ids: list[str] = Field(default_factory=list)
    steer_mode: bool = False
    steer_active_run: bool = False


__all__ = ["ChatSessionCreate", "ChatSessionPatch", "ChatMessageCreate"]
