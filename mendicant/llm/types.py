"""Shared types for native LLM transports, profile pool, and turn runner."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class ToolInvocation:
    id: str
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)
    raw_arguments: str | None = None
    parse_error: str | None = None


@dataclass
class LLMCallResult:
    content: str = ""
    tool_calls: list[ToolInvocation] = field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cost_usd: float | None = None
    model: str = ""
    profile_id: str = ""
    finish_reason: str = "stop"
    reasoning: str | None = None
    reasoning_blocks: list[dict[str, Any]] | None = None
    reasoning_tokens: int | None = None


@dataclass
class ToolDispatchResult:
    content: str
    is_error: bool = False
    artifact_id: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


class UsageLimitExceeded(Exception):
    """Raised before provider HTTP when a task or global budget is exhausted."""


class LLMError(Exception):
    """Normalized LLM transport/provider failure with a retry/failover kind."""

    def __init__(
        self,
        message: str = "",
        *,
        kind: str = "bad_request",
        status_code: int | None = None,
    ) -> None:
        self.kind = kind
        self.status_code = status_code
        super().__init__(message or kind)


__all__ = [
    "LLMCallResult",
    "LLMError",
    "ToolDispatchResult",
    "ToolInvocation",
    "UsageLimitExceeded",
]
