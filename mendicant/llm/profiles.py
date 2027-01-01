"""Connection testing, model discovery, and capability probing for LLM profiles."""

from __future__ import annotations

import os
import time
from datetime import datetime, timezone
from typing import Any

import httpx

from mendicant.db.models import LLMProfile
from mendicant.db.tx import run_read_tx
from mendicant.inference.registry import get_adapter, normalize_protocol
from mendicant.inference.types import (
    AdapterProfile,
    InferenceRequest,
    ReasoningOptions,
)
from mendicant.llm.types import LLMError
from mendicant.security.crypto import decrypt_value
from mendicant.security.redaction import redact_text, register_secret_value
from mendicant.security.ssrf import UnsafeURLError, validate_outbound_url

DEFAULT_TIMEOUT_S = 300.0
DISCOVERY_TIMEOUT_S = 30.0


def _clean_error(exc: Exception, key: str | None) -> str:
    text = str(exc) or type(exc).__name__
    if key:
        text = text.replace(key, "<redacted>")
    return redact_text(text)




def _validate_url_or_raise(base_url: str) -> None:
    validate_outbound_url(base_url, allow_private=True, allow_loopback=True, resolve_dns=False)


def _decrypt_row_key(row: LLMProfile) -> str | None:
    if row.api_key_ciphertext and row.api_key_nonce:
        return decrypt_value(
            row.api_key_ciphertext,
            row.api_key_nonce,
            aad=f"llm_profile:{row.id}:api_key",
        )
    return None


def _row_auth_method(row: LLMProfile) -> str:
    am = getattr(row, "auth_method", None)
    if am in ("none", "api_key", "env"):
        return str(am)
    if row.api_key_env:
        return "env"
    if row.api_key_ciphertext:
        return "api_key"
    return "none"


def _url_matches(a: str | None, b: str | None) -> bool:
    return (str(a or "").strip().rstrip("/")) == (str(b or "").strip().rstrip("/"))


async def resolve_profile_config(
    session_factory,
    *,
    profile_data: dict[str, Any] | None = None,
    profile_id: str | None = None,
    require_model: bool = True,
) -> dict[str, Any]:
    """Resolve merged profile settings and auth safely for unsaved or saved config.

    Stored credentials are reused only when the target base_url and auth
    configuration match the stored row (or no conflicting override is given).
    Raises ValueError on invalid protocol, URL (UnsafeURLError subclass), or auth.
    """
    data = dict(profile_data or {})
    effective_profile_id = profile_id or data.get("profile_id")
    row: LLMProfile | None = None
    if effective_profile_id is not None:
        row = await run_read_tx(session_factory, lambda s: s.get(LLMProfile, effective_profile_id))
        if row is None:
            raise ValueError(f"LLM profile not found: {effective_profile_id}")

    inline_api_key = data.get("api_key")
    inline_api_env = data.get("api_key_env")
    if inline_api_key and inline_api_env:
        raise ValueError("api_key and api_key_env are mutually exclusive")

    base_url = str(
        data.get("base_url")
        if data.get("base_url") is not None
        else (row.base_url if row is not None else "")
    ).strip()
    _validate_url_or_raise(base_url)

    raw_proto = data.get("protocol")
    if raw_proto is None and row is not None:
        raw_proto = row.protocol
    protocol = normalize_protocol(raw_proto or "openai_chat")
    auth_method_in = data.get("auth_method")
    clear_key = bool(data.get("clear_api_key")) or auth_method_in == "none"

    # Determine stored credential reuse eligibility.
    auth_config_changed = False
    if row is not None:
        row_auth = _row_auth_method(row)
        if data.get("base_url") is not None and not _url_matches(data.get("base_url"), row.base_url):
            auth_config_changed = True
        if auth_method_in is not None and auth_method_in != row_auth:
            auth_config_changed = True
        if "api_key_env" in data and data.get("api_key_env") != row.api_key_env:
            auth_config_changed = True
        if clear_key:
            auth_config_changed = True

    reuse_stored = (
        row is not None
        and not auth_config_changed
        and not inline_api_key
        and not inline_api_env
        and not clear_key
    )

    api_key: str | None = None
    if not clear_key:
        if inline_api_key:
            api_key = str(inline_api_key)
        elif inline_api_env:
            api_key = os.environ.get(str(inline_api_env))
            if not api_key:
                raise ValueError(f"environment variable {inline_api_env} is not set on the server process")
        elif reuse_stored and row is not None:
            row_auth = _row_auth_method(row)
            if row_auth == "api_key":
                api_key = _decrypt_row_key(row)
            elif row_auth == "env" and row.api_key_env:
                api_key = os.environ.get(row.api_key_env)
                if not api_key:
                    raise ValueError(f"environment variable {row.api_key_env} is not set on the server process")
            # keyless profile (auth_method 'none') -> no key
        elif row is not None and auth_config_changed and not (auth_method_in == "none"):
            if (row.api_key_ciphertext or row.api_key_env) and data.get("base_url") is not None:
                raise ValueError(
                    "Stored API credentials are not reused for a changed base_url; provide api_key explicitly or use auth_method 'none'"
                )

    if api_key:
        register_secret_value(str(api_key))

    def _field(name: str, default: Any = None) -> Any:
        if name in data:
            return data[name]
        if row is not None:
            return getattr(row, name, default)
        return default

    timeout_raw = data.get("timeout_s")
    if timeout_raw is None and row is not None:
        timeout_raw = row.timeout_s
    timeout_s = float(timeout_raw if timeout_raw is not None else DEFAULT_TIMEOUT_S)

    model = str(data.get("model") if data.get("model") is not None else (row.model if row is not None else "") or "")
    eff_effort = data.get("reasoning_effort")
    if "reasoning_effort" not in data and row is not None:
        eff_effort = row.reasoning_effort
    eff_budget = data.get("reasoning_budget_tokens")
    if "reasoning_budget_tokens" not in data and row is not None:
        eff_budget = row.reasoning_budget_tokens

    extra_params: dict[str, Any] = {}
    if "extra_params" not in data and row is not None and isinstance(row.extra_params, dict):
        extra_params.update(row.extra_params)
    if isinstance(data.get("extra_params"), dict):
        extra_params.update(data["extra_params"])

    ctx = data.get("context_window_k") if "context_window_k" in data else (row.context_window_k if row is not None else None)
    return {
        "profile_id": str(effective_profile_id or "unsaved"),
        "base_url": base_url,
        "model": model,
        "protocol": protocol,
        "api_key": api_key,
        "timeout_s": timeout_s,
        "max_tokens": _field("max_tokens"),
        "temperature": data.get("temperature") if "temperature" in data else (row.temperature if row is not None else None),
        "context_window_k": ctx,
        "reasoning": ReasoningOptions(effort=eff_effort, budget_tokens=eff_budget) if (eff_effort or eff_budget) else None,
        "extra_params": extra_params,
    }


def _adapter_profile(cfg: dict[str, Any]) -> AdapterProfile:
    return AdapterProfile(
        profile_id=str(cfg["profile_id"]),
        protocol=str(cfg["protocol"]),
        base_url=str(cfg["base_url"]),
        model=str(cfg["model"]),
        api_key=cfg.get("api_key"),
        timeout_s=float(cfg.get("timeout_s") or DEFAULT_TIMEOUT_S),
        max_tokens=cfg.get("max_tokens"),
        temperature=cfg.get("temperature"),
        context_window_k=cfg.get("context_window_k"),
        extra_params=dict(cfg.get("extra_params") or {}),
    )


def _suggested_max_tokens(ctx: int | None) -> int:
    if ctx:
        return min(4096, max(256, int(int(ctx) * 1000 * 0.25)))
    return 2048


async def discover_models(
    session_factory,
    *,
    profile_data: dict[str, Any] | None = None,
    profile_id: str | None = None,
) -> dict[str, Any]:
    """Discover models independently of any model selection or inference call."""
    cfg = await resolve_profile_config(
        session_factory, profile_data=profile_data, profile_id=profile_id, require_model=False
    )
    adapter = get_adapter(cfg["protocol"])
    ap = _adapter_profile(cfg)
    checked_at = datetime.now(timezone.utc).isoformat()
    try:
        async with httpx.AsyncClient(follow_redirects=False) as client:
            infos = await adapter.list_models(client, ap, timeout_s=DISCOVERY_TIMEOUT_S)
        models = [m.to_dict() for m in infos]
        return {
            "ok": True,
            "models": models,
            "model_ids": [m["id"] for m in models],
            "count": len(models),
            "checked_at": checked_at,
            "error_redacted": None,
        }
    except Exception as exc:
        if isinstance(exc, UnsafeURLError) or (isinstance(exc, ValueError) and not isinstance(exc, LLMError)):
            raise
        return {
            "ok": False,
            "models": [],
            "model_ids": [],
            "count": 0,
            "checked_at": checked_at,
            "error_redacted": _clean_error(exc, cfg.get("api_key")),
        }


def _weather_tools() -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": "get_weather",
                "description": "Get the current weather for a city.",
                "parameters": {
                    "type": "object",
                    "properties": {"city": {"type": "string"}},
                    "required": ["city"],
                },
            },
        }
    ]


async def _probe_tools(
    adapter: Any, ap: AdapterProfile, *, client: httpx.AsyncClient
) -> tuple[bool, str, str | None]:
    dummy_tools = _weather_tools()
    probe_messages = [{"role": "user", "content": "Use the get_weather tool to check the weather in Paris. Call the tool now."}]
    caps = adapter.capabilities
    native_mode = False
    tool_resp = None
    forced_choice: Any = {"type": "function", "function": {"name": "get_weather"}}

    async def _call(tc: Any):
        return await adapter.complete(
            client,
            ap,
            InferenceRequest(
                messages=probe_messages,
                tools=dummy_tools,
                tool_choice=tc,
                max_tokens=min(512, ap.max_tokens) if ap.max_tokens else None,
            ),
            stream=False,
        )

    if caps.get("forced_tool_choice"):
        try:
            tool_resp = await _call(forced_choice)
            native_mode = True
        except LLMError as exc:
            if exc.kind not in ("bad_request", "server"):
                raise
    if tool_resp is None and caps.get("native_tools"):
        try:
            tool_resp = await _call("auto")
            native_mode = False
        except LLMError as exc:
            if exc.kind not in ("bad_request", "server"):
                raise
    if tool_resp is None or not tool_resp.tool_calls:
        try:
            tool_resp = await adapter.complete(
                client,
                ap,
                InferenceRequest(messages=probe_messages, tools=dummy_tools, tool_choice=None),
                stream=False,
            )
            native_mode = False
        except LLMError as exc:
            if exc.kind not in ("bad_request", "server"):
                raise
            tool_resp = None
    ok = bool(tool_resp and tool_resp.tool_calls)
    mode_str = "native_tool_choice_supported" if (ok and native_mode) else "prompt_tool_supported"
    warning = None if ok else "model did not emit a tool call in test; prompt-based tool use may still work"
    return ok, mode_str, warning


async def test_llm_connection(
    session_factory,
    *,
    profile_data: dict[str, Any] | None = None,
    profile_id: str | None = None,
    fetch_models: bool = False,
) -> dict[str, Any]:
    """Test chat plus tool-calling on the supplied (unsaved or saved) configuration."""
    try:
        cfg = await resolve_profile_config(
            session_factory, profile_data=profile_data, profile_id=profile_id, require_model=True
        )
    except LLMError as exc:
        return {
            "ok": False,
            "latency_ms": None,
            "model": str((profile_data or {}).get("model") or ""),
            "tool_calling_ok": False,
            "tool_choice_mode": None,
            "context_window_k": (profile_data or {}).get("context_window_k"),
            "suggested_max_tokens": _suggested_max_tokens((profile_data or {}).get("context_window_k")),
            "warning": None,
            "error_redacted": _clean_error(exc, None),
        }
    ctx = cfg.get("context_window_k")
    result: dict[str, Any] = {
        "ok": False,
        "latency_ms": None,
        "model": cfg["model"],
        "tool_calling_ok": False,
        "tool_choice_mode": None,
        "context_window_k": ctx,
        "suggested_max_tokens": _suggested_max_tokens(ctx),
        "warning": None,
        "error_redacted": None,
    }
    if not cfg["model"]:
        result["error_redacted"] = "model is required"
        return result
    if not cfg["protocol"]:
        result["error_redacted"] = "protocol is required"
        return result

    adapter = get_adapter(cfg["protocol"])
    ap = _adapter_profile(cfg)
    key = cfg.get("api_key")
    try:
        async with httpx.AsyncClient(follow_redirects=False) as client:
            start = time.monotonic()
            await adapter.complete(
                client,
                ap,
                InferenceRequest(
                    messages=[{"role": "user", "content": "Reply with the single word: OK"}],
                    max_tokens=min(256, int(ap.max_tokens)) if ap.max_tokens else None,
                ),
                stream=False,
            )
            result["latency_ms"] = round((time.monotonic() - start) * 1000.0, 2)
            result["ok"] = True
            try:
                ok_tools, mode_str, warning = await _probe_tools(adapter, ap, client=client)
                result["tool_calling_ok"] = ok_tools
                result["tool_choice_mode"] = mode_str if ok_tools else None
                result["warning"] = warning
            except Exception as tool_exc:
                result["warning"] = _clean_error(tool_exc, key)
            if fetch_models:
                try:
                    infos = await adapter.list_models(client, ap, timeout_s=DISCOVERY_TIMEOUT_S)
                    result["models"] = [m.id for m in infos]
                except Exception:
                    result["models"] = []
            return result
    except Exception as exc:
        result["error_redacted"] = _clean_error(exc, key)
        return result


def _tri(status: str, reason: str | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {"status": status}
    if reason:
        out["reason"] = reason
    return out


async def test_model_capabilities(
    session_factory,
    *,
    profile_data: dict[str, Any] | None = None,
    profile_id: str | None = None,
) -> dict[str, Any]:
    """Probe model capabilities independently; report supported/unsupported/unknown."""
    cfg = await resolve_profile_config(
        session_factory, profile_data=profile_data, profile_id=profile_id, require_model=True
    )
    adapter = get_adapter(cfg["protocol"])
    caps = adapter.capabilities
    ap = _adapter_profile(cfg)
    key = cfg.get("api_key")

    result: dict[str, Any] = {
        "ok": False,
        "protocol": cfg["protocol"],
        "model": cfg["model"],
        "capabilities": {},
        "error_redacted": None,
    }
    if not cfg["model"]:
        result["error_redacted"] = "model is required"
        return result

    try:
        async with httpx.AsyncClient(follow_redirects=False) as client:
            try:
                infos = await adapter.list_models(client, ap, timeout_s=DISCOVERY_TIMEOUT_S)
                result["capabilities"]["model_listing"] = _tri("supported", f"Discovered {len(infos)} model(s)")
            except Exception as disc_exc:
                result["capabilities"]["model_listing"] = _tri("unsupported", _clean_error(disc_exc, key))
            # Basic connectivity / streaming probe
            streamed_pieces: list[str] = []

            async def _on_piece(p: str) -> None:
                streamed_pieces.append(p)

            try:
                await adapter.complete(
                    client,
                    ap,
                    InferenceRequest(
                        messages=[{"role": "user", "content": "Reply with the single word: OK"}],
                        max_tokens=min(256, int(ap.max_tokens)) if ap.max_tokens else None,
                    ),
                    on_delta=_on_piece,
                    stream=True,
                )
                result["ok"] = True
                result["capabilities"]["streaming"] = _tri(
                    "supported",
                    "Stream completed" if streamed_pieces else "Completed (server may have used non-stream response; no text deltas emitted)",
                )
            except LLMError as exc:
                result["capabilities"]["streaming"] = (
                    _tri("unsupported", _clean_error(exc, key))
                    if exc.kind == "bad_request"
                    else _tri("unknown", _clean_error(exc, key))
                )
                raise

            # Tool calling probe (never assumed from protocol support)
            try:
                ok_tools, mode_str, warn = await _probe_tools(adapter, ap, client=client)
                result["capabilities"]["tool_calling"] = (
                    _tri("supported", f"Tool call observed ({mode_str})") if ok_tools else _tri("unknown", warn or "Model did not emit a tool call in probe")
                )
            except LLMError as exc:
                if exc.kind == "bad_request":
                    result["capabilities"]["tool_calling"] = _tri("unsupported", _clean_error(exc, key))
                else:
                    result["capabilities"]["tool_calling"] = _tri("unknown", _clean_error(exc, key))

            # Forced tool choice probe when protocol allows
            if caps.get("forced_tool_choice"):
                try:
                    forced = await adapter.complete(
                        client,
                        ap,
                        InferenceRequest(
                            messages=[{"role": "user", "content": "Call get_weather for Paris now."}],
                            tools=_weather_tools(),
                            tool_choice={"type": "function", "function": {"name": "get_weather"}},
                        ),
                        stream=False,
                    )
                    hit = any(tc.name == "get_weather" for tc in forced.tool_calls)
                    result["capabilities"]["tool_choice"] = (
                        _tri("supported", "Forced tool_choice honored") if hit else _tri("unknown", "Forced tool probe did not select requested tool")
                    )
                except LLMError as exc:
                    result["capabilities"]["tool_choice"] = (
                        _tri("unsupported", _clean_error(exc, key))
                        if exc.kind == "bad_request"
                        else _tri("unknown", _clean_error(exc, key))
                    )
            else:
                result["capabilities"]["tool_choice"] = _tri("unsupported", "Protocol adapter does not support forced tool_choice")

            # Reasoning capability: test configured reasoning or detect reasoning metadata
            r_opt = ap_reasoning_from_cfg(cfg)
            if r_opt is None and not (caps.get("reasoning_effort") or caps.get("reasoning_budget")):
                result["capabilities"]["reasoning"] = _tri("unsupported", "Protocol adapter has no reasoning parameter support")
            else:
                try:
                    probe_ap = ap
                    r_req = InferenceRequest(
                        messages=[{"role": "user", "content": "Briefly reason, then reply with OK."}],
                        reasoning=r_opt,
                        max_tokens=(int(ap.max_tokens) if ap.max_tokens else (r_opt.budget_tokens + 1024 if r_opt and r_opt.budget_tokens else None)),
                    )
                    res = await adapter.complete(client, probe_ap, r_req, stream=False)
                    if res.reasoning or res.reasoning_tokens:
                        result["capabilities"]["reasoning"] = _tri("supported", "Reasoning content or reasoning token usage returned")
                    else:
                        result["capabilities"]["reasoning"] = _tri("unknown", "Probe succeeded but no reasoning output observed (model default may disable it)")
                except LLMError as exc:
                    if exc.kind == "bad_request":
                        result["capabilities"]["reasoning"] = _tri("unsupported", _clean_error(exc, key))
                    else:
                        result["capabilities"]["reasoning"] = _tri("unknown", _clean_error(exc, key))
    except LLMError as exc:
        result["error_redacted"] = _clean_error(exc, key)
    except Exception as exc:
        result["error_redacted"] = _clean_error(exc, key)
    return result


def ap_reasoning_from_cfg(cfg: dict[str, Any]) -> ReasoningOptions | None:
    r = cfg.get("reasoning")
    if r and not r.is_empty():
        return r
    return None


__all__ = [
    "discover_models",
    "resolve_profile_config",
    "test_llm_connection",
    "test_model_capabilities",
]
