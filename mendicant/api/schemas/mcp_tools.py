"""Pydantic request models for MCP servers, skills, and custom tools."""

from __future__ import annotations


from pydantic import BaseModel, ConfigDict




class SkillTrustIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    trust: str




