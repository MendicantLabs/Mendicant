"""Canonical transport request/profile/model types for shared inference adapters."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


DEFAULT_TIMEOUT_S = 300.0
LEGACY_COMPLETIONS_FALLBACK_MAX_TOKENS = 1024
ANTHROPIC_FALLBACK_MAX_TOKENS = 4096

AUTH_METHODS = ("none", "api_key", "env")


@dataclass(frozen=True)
class ReasoningOptions:
    effort: str | None = None
    budget_tokens: int | None = None

    def is_empty(self) -> bool:
        return self.effort is None and self.budget_tokens is None


@dataclass
class AdapterProfile:
    profile_id: str
    protocol: str
    base_url: str
    model: str
    api_key: str | None = None
    timeout_s: float = DEFAULT_TIMEOUT_S
    max_tokens: int | None = None
    temperature: float | None = None
    context_window_k: int | None = None
    extra_params: dict[str, Any] = field(default_factory=dict)



@dataclass
class InferenceRequest:
    messages: list[dict[str, Any]]
    system_prompt: str | None = None
    tools: list[dict[str, Any]] | None = None
    tool_choice: Any = None
    max_tokens: int | None = None
    temperature: float | None = None
    top_p: float | None = None
    stop: list[str] | None = None
    reasoning: ReasoningOptions | None = None
    extra_params: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ModelInfo:
    id: str
    label: str | None = None
    supports_tools: bool | None = None
    context_window: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "supports_tools": self.supports_tools,
            "context_window": self.context_window,
        }


def pget(profile: Any, key: str, default: Any = None) -> Any:
    if isinstance(profile, dict):
        return profile.get(key, default)
    return getattr(profile, key, default)


def adapter_profile_from_obj(profile: Any, protocol: str, api_key: str | None = None) -> AdapterProfile:
    """Build AdapterProfile from ResolvedProfile, ORM row, or SimpleNamespace."""
    key = api_key if api_key is not None else pget(profile, "api_key", None)
    raw_timeout = pget(profile, "timeout_s", DEFAULT_TIMEOUT_S)
    try:
        timeout_s = float(raw_timeout if raw_timeout is not None else DEFAULT_TIMEOUT_S)
    except (TypeError, ValueError):
        timeout_s = DEFAULT_TIMEOUT_S
    return AdapterProfile(
        profile_id=str(pget(profile, "profile_id", None) or pget(profile, "id", "") or ""),
        protocol=protocol,
        base_url=str(pget(profile, "base_url", "") or ""),
        model=str(pget(profile, "model", "") or ""),
        api_key=key or None,
        timeout_s=timeout_s,
        max_tokens=pget(profile, "max_tokens", None),
        temperature=pget(profile, "temperature", None),
        context_window_k=pget(profile, "context_window_k", None),
        extra_params=dict(pget(profile, "extra_params", None) or {}),
    )
