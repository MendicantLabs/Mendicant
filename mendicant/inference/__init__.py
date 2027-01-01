"""Shared protocol-adapter inference layer (httpx + stdlib only)."""

from mendicant.inference.registry import (
    ANTHROPIC_MESSAGES,
    OLLAMA_NATIVE,
    OPENAI_CHAT,
    OPENAI_COMPLETIONS,
    OPENAI_RESPONSES,
    PROTOCOL_LABELS,
    SUPPORTED_PROTOCOLS,
    adapter_capabilities,
    default_provider_type,
    get_adapter,
    normalize_protocol,
)
from mendicant.inference.types import AdapterProfile, InferenceRequest, ModelInfo, ReasoningOptions

__all__ = [
    "AdapterProfile",
    "InferenceRequest",
    "ModelInfo",
    "ReasoningOptions",
    "SUPPORTED_PROTOCOLS",
    "PROTOCOL_LABELS",
    "OPENAI_CHAT",
    "OPENAI_RESPONSES",
    "OPENAI_COMPLETIONS",
    "ANTHROPIC_MESSAGES",
    "OLLAMA_NATIVE",
    "adapter_capabilities",
    "default_provider_type",
    "get_adapter",
    "normalize_protocol",
]
