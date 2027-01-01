"""Pydantic request schemas for asset routes."""

from __future__ import annotations

from pydantic import BaseModel




class AssetPatch(BaseModel):
    company: str | None = None
    in_scope: bool | None = None
    notes: str | None = None


class TaskAssetCreate(BaseModel):
    asset_id: str | None = None
    node_type: str | None = None
    value: str | None = None
    in_scope: bool = True


class EngagementAssetScopePatch(BaseModel):
    in_scope: bool
