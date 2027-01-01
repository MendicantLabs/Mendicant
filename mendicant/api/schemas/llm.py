"""Pydantic request models and shared validation for LLM profiles and roles."""

from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from mendicant.inference.registry import (
    SUPPORTED_PROTOCOLS,
    default_provider_type,
    normalize_protocol,
)

ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
REASONING_EFFORTS = ("low", "medium", "high")
AUTH_METHODS = ("none", "api_key", "env")


def _check_optional_numbers(data: dict[str, Any]) -> None:
    ranges = {
        "temperature": (0.0, 2.0),
        "max_tokens": (1, 200000),
        "context_window_k": (1, 1000),
        "timeout_s": (1.0, 600.0),
        "max_concurrent": (0, 10000),
        "reasoning_budget_tokens": (1, 200000),
    }
    for key, (lo, hi) in ranges.items():
        val = data.get(key)
        if val is None:
            continue
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not (lo <= val <= hi):
            raise ValueError(f"{key} must be a number between {lo} and {hi}")


def validate_profile_combination(data: dict[str, Any], *, existing_auth: bool = False) -> dict[str, Any]:
    """Validate merged profile state identically for create and partial update."""
    merged = dict(data)
    if "name" in merged and merged["name"] is not None:
        if not isinstance(merged["name"], str) or not (1 <= len(merged["name"]) <= 128):
            raise ValueError("name must be 1..128 characters")
    if "model" in merged and merged["model"] is not None:
        if not isinstance(merged["model"], str) or not (1 <= len(merged["model"]) <= 192):
            raise ValueError("model must be 1..192 characters")
    if "base_url" in merged and merged["base_url"] is not None:
        if not isinstance(merged["base_url"], str) or not (1 <= len(merged["base_url"]) <= 512):
            raise ValueError("base_url must be 1..512 characters")
    if "protocol" in merged and merged["protocol"] is not None:
        merged["protocol"] = normalize_protocol(merged["protocol"])
    _check_optional_numbers(merged)
    if (
        merged.get("max_tokens") is not None
        and merged.get("context_window_k") is not None
        and float(merged["max_tokens"]) >= float(merged["context_window_k"]) * 1000
    ):
        raise ValueError("max_tokens must be smaller than context_window_k * 1000")
    eff = merged.get("reasoning_effort")
    if eff is not None and eff not in REASONING_EFFORTS:
        raise ValueError(f"reasoning_effort must be one of {', '.join(REASONING_EFFORTS)}")

    # Authentication method separation and mutual exclusion.
    api_key = merged.get("api_key")
    api_key_env = merged.get("api_key_env")
    auth_method = merged.get("auth_method")
    if api_key and api_key_env:
        raise ValueError("api_key and api_key_env are mutually exclusive; choose one authentication method")
    if auth_method is not None and auth_method not in AUTH_METHODS:
        raise ValueError(f"auth_method must be one of {', '.join(AUTH_METHODS)}")
    if auth_method == "env" and not api_key_env:
        raise ValueError("auth_method 'env' requires api_key_env")
    if auth_method == "api_key" and api_key_env:
        raise ValueError("auth_method 'api_key' is mutually exclusive with api_key_env")
    if auth_method == "env" and api_key:
        raise ValueError("auth_method 'env' is mutually exclusive with api_key")
    if auth_method == "none" and (api_key or api_key_env):
        raise ValueError("auth_method 'none' cannot be combined with api_key or api_key_env")
    if auth_method == "api_key" and not (api_key or existing_auth):
        raise ValueError("auth_method 'api_key' requires api_key or a stored profile key")
    if api_key_env is not None and api_key_env != "" and not ENV_NAME_RE.match(str(api_key_env)):
        raise ValueError("api_key_env must be a valid environment variable name")
    return merged


def resolved_auth_method(data: dict[str, Any], *, existing_auth: bool = False) -> str:
    if data.get("auth_method") in AUTH_METHODS:
        return str(data["auth_method"])
    if data.get("api_key_env"):
        return "env"
    if data.get("api_key"):
        return "api_key"
    if existing_auth:
        return "keep"
    return "none"


class LLMProfileFields(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=128)
    provider: str = Field(default="custom", min_length=1, max_length=64)
    provider_type: str | None = None
    protocol: str = "openai_chat"
    model: str = Field(min_length=1, max_length=192)
    base_url: str = Field(min_length=1, max_length=512)
    api_key: str | None = None
    clear_api_key: bool = False
    auth_method: str | None = None
    api_key_env: str | None = Field(default=None, max_length=128)
    temperature: float | None = Field(default=None, ge=0, le=2)
    max_tokens: int | None = Field(default=None, ge=1, le=200000)
    context_window_k: int | None = Field(default=None, ge=1, le=1000)
    timeout_s: float = Field(default=300.0, ge=1, le=600)
    max_concurrent: int = Field(default=0, ge=0, le=10000)
    reasoning_effort: str | None = None
    reasoning_budget_tokens: int | None = Field(default=None, ge=1, le=200000)
    extra_params: dict = Field(default_factory=dict)
    is_default: bool = False
    is_planner_default: bool = False
    is_worker_default: bool = False
    enabled: bool = True

    @field_validator("protocol")
    @classmethod
    def _norm_protocol(cls, value: str) -> str:
        return normalize_protocol(value)

    @field_validator("provider_type")
    @classmethod
    def _provider_type_optional(cls, value: str | None) -> str | None:
        return value if value is None or str(value).strip() else None

    @model_validator(mode="after")
    def _check_consistency(self):
        d = validate_profile_combination(
            self.model_dump(), existing_auth=bool(self.api_key) and self.auth_method in (None, "api_key")
        )
        object.__setattr__(self, "protocol", d["protocol"])
        return self

    def resolved_protocol_and_type(self) -> tuple[str, str]:
        proto = normalize_protocol(self.protocol)
        return proto, self.provider_type or default_provider_type(proto)


class LLMProfilePatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=128)
    provider: str | None = Field(default=None, min_length=1, max_length=64)
    provider_type: str | None = None
    protocol: str | None = None
    model: str | None = Field(default=None, min_length=1, max_length=192)
    base_url: str | None = Field(default=None, min_length=1, max_length=512)
    api_key: str | None = None
    clear_api_key: bool | None = None
    auth_method: str | None = None
    api_key_env: str | None = Field(default=None, max_length=128)
    temperature: float | None = Field(default=None, ge=0, le=2)
    max_tokens: int | None = Field(default=None, ge=1, le=200000)
    context_window_k: int | None = Field(default=None, ge=1, le=1000)
    timeout_s: float | None = Field(default=None, ge=1, le=600)
    max_concurrent: int | None = Field(default=None, ge=0, le=10000)
    reasoning_effort: str | None = None
    reasoning_budget_tokens: int | None = Field(default=None, ge=1, le=200000)
    extra_params: dict | None = None
    is_default: bool | None = None
    is_planner_default: bool | None = None
    is_worker_default: bool | None = None
    enabled: bool | None = None

    @field_validator("protocol")
    @classmethod
    def _norm_protocol(cls, value: str | None) -> str | None:
        return normalize_protocol(value) if value is not None else None


class ActiveLLMSettingsIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    default_profile_id: str | None = None
    planner_profile_id: str | None = None
    worker_profile_id: str | None = None


class RolePatchIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    system_prompt: str | None = Field(default=None, min_length=1, max_length=50000)
    llm_profile_id: str | None = None
    max_steps: int | None = Field(default=None, ge=1, le=200)
    temperature: float | None = Field(default=None, ge=0, le=2)
    extra: dict | None = None


__all__ = [
    "ActiveLLMSettingsIn",
    "LLMProfileFields",
    "LLMProfilePatch",
    "RolePatchIn",
    "SUPPORTED_PROTOCOLS",
    "default_provider_type",
    "resolved_auth_method",
    "validate_profile_combination",
]
