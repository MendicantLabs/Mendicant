"""Shared agent scope, policy, and human-in-the-loop primitives.

Production orchestration lives in :mod:`mendicant.engine`; live HTTP, CLI, and
policy integrations import their specific submodules directly.
"""

from .hitl import ApprovalGate, ApprovalQueue, ToolRejected, auto_approve, auto_reject
from .scope import EngagementScope, extract_targets

__all__ = [
    "ApprovalGate",
    "ApprovalQueue",
    "EngagementScope",
    "ToolRejected",
    "auto_approve",
    "auto_reject",
    "extract_targets",
]
