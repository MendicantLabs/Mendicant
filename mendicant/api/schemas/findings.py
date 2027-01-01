"""Pydantic request schemas for findings and evidence routes."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class FindingPatch(BaseModel):
    title: str | None = None
    description: str | None = None
    reproduction_steps: str | None = None
    remediation: str | None = None
    severity: str | None = None
    vuln_type: str | None = None
    cvss_score: float | None = None
    engagement_id: str | None = None
    confirm_scope: bool = False


class FindingVerifyBody(BaseModel):
    reviewer_note: str | None = None
    evidence_ids: list[str] = []
    method: Literal["human", "deterministic"]


class FindingRetractBody(BaseModel):
    reason: str = ""


class EvidenceLinkBody(BaseModel):
    evidence_id: str | None = None
    traffic_id: int | None = None


class FindingDispositionBody(BaseModel):
    retest_status: Literal["fixed", "still_reproducible", "cannot_confirm"]
    reason: str = Field(min_length=2, max_length=2000)
