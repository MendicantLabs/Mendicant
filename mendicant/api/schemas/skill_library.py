"""Pydantic schemas for instructional skill library CRUD and import."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class InstructionalSkillCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=8000)
    content: str = Field(min_length=1)
    version: str = Field(default="", max_length=64)
    skill_key: str | None = Field(default=None, max_length=128)
    format: str = Field(default="markdown")


class InstructionalSkillPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=8000)
    content: str | None = Field(default=None, min_length=1)
    version: str | None = Field(default=None, max_length=64)
    enabled: bool | None = None
    trust: str | None = None


class SkillImportBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    content: str = Field(min_length=1)
    filename: str | None = Field(default=None, max_length=256)
    format: str | None = Field(default=None, max_length=32)
    name: str | None = Field(default=None, max_length=200)
    skill_key: str | None = Field(default=None, max_length=128)
