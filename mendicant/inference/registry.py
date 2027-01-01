"""Canonical inference protocol registry and legacy identifier normalization."""

from __future__ import annotations

from typing import Any

OPENAI_CHAT = "openai_chat"
OPENAI_RESPONSES = "openai_responses"
OPENAI_COMPLETIONS = "openai_completions"
ANTHROPIC_MESSAGES = "anthropic_messages"
OLLAMA_NATIVE = "ollama_native"

SUPPORTED_PROTOCOLS = (
    OPENAI_CHAT,
    OPENAI_RESPONSES,
    OPENAI_COMPLETIONS,
    ANTHROPIC_MESSAGES,
    OLLAMA_NATIVE,
)

PROTOCOL_LABELS = {
    OPENAI_CHAT: "OpenAI Chat Completions",
    OPENAI_RESPONSES: "OpenAI Responses API",
    OPENAI_COMPLETIONS: "OpenAI Legacy Text Completions",
    ANTHROPIC_MESSAGES: "Anthropic Messages",
    OLLAMA_NATIVE: "Ollama Native Chat",
}

PROTOCOL_ALIASES = {
    "openai": OPENAI_CHAT,
    "openai_compatible": OPENAI_CHAT,
    "anthropic": ANTHROPIC_MESSAGES,
}



def normalize_protocol(value: str | None) -> str:
    """Return canonical protocol identifier or raise ValueError for unknown ones."""
    raw = str(value or "").strip().lower()
    if raw in SUPPORTED_PROTOCOLS:
        return raw
    if raw in PROTOCOL_ALIASES:
        return PROTOCOL_ALIASES[raw]
    supported = ", ".join(SUPPORTED_PROTOCOLS)
    raise ValueError(
        f"Unsupported inference protocol {value!r}. Supported protocols: {supported}. "
        "Legacy aliases: openai -> openai_chat, anthropic -> anthropic_messages. "
        "Codex CLI and Claude Code are execution backends, not HTTP protocols."
    )


def default_provider_type(protocol: str) -> str:
    canonical = normalize_protocol(protocol)
    return "anthropic" if canonical == ANTHROPIC_MESSAGES else "openai_compatible"




def get_adapter(protocol: str | None) -> Any:
    """Return a singleton adapter instance for a supported canonical/alias protocol."""
    canonical = normalize_protocol(protocol)
    from mendicant.inference.adapters.anthropic_messages import AnthropicMessagesAdapter
    from mendicant.inference.adapters.ollama_native import OllamaNativeAdapter
    from mendicant.inference.adapters.openai_chat import OpenAIChatAdapter
    from mendicant.inference.adapters.openai_completions import OpenAICompletionsAdapter
    from mendicant.inference.adapters.openai_responses import OpenAIResponsesAdapter

    instances = {
        OPENAI_CHAT: OpenAIChatAdapter,
        OPENAI_RESPONSES: OpenAIResponsesAdapter,
        OPENAI_COMPLETIONS: OpenAICompletionsAdapter,
        ANTHROPIC_MESSAGES: AnthropicMessagesAdapter,
        OLLAMA_NATIVE: OllamaNativeAdapter,
    }
    return instances[canonical]()


def adapter_capabilities(protocol: str) -> dict[str, Any]:
    """Static adapter-level protocol capabilities (not model guarantees)."""
    return get_adapter(protocol).capabilities
