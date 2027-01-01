# Mendicant Inference Protocols and Profile Configuration

This document describes Mendicant's unified HTTP inference layer in `mendicant/inference/` and how profiles, provider presets, protocols, authentication, reasoning settings, and execution backends fit together.

## 1. Separation of concepts

Mendicant separates five concepts that older code mixed together:

- **Provider identity (`provider`):** a human-readable label such as `openai`, `anthropic`, `ollama`, or `custom`. It never selects the HTTP wire format on its own.
- **Inference protocol (`protocol`):** canonical identifier for the HTTP API format spoken to the endpoint. One of five supported values:
  - `openai_chat` (UI label: OpenAI Chat Completions)
  - `openai_responses` (UI label: OpenAI Responses API)
  - `openai_completions` (UI label: OpenAI Legacy Text Completions)
  - `anthropic_messages` (UI label: Anthropic Messages)
  - `ollama_native` (UI label: Ollama Native Chat)
- **Authentication method (`auth_method`):** `none` (keyless), `api_key` (stored encrypted API key or explicit key on unsaved editor forms), or `env` (environment variable named by `api_key_env` read by the server process). Stored API keys and environment-variable names are strictly mutually exclusive: setting one clears the other. How the credential is placed on the wire (for example `Authorization: Bearer` versus `x-api-key`) is decided by the protocol adapter, not the provider label.
- **Model capabilities:** reported as tri-state `supported`, `unsupported`, or `unknown` by capability probes. A protocol supporting native tools does not guarantee that a specific model will call them.
- **Execution backend:** HTTP inference uses adapters in `mendicant/inference/`. Codex CLI and Claude Code are local subprocess **execution backends**, not HTTP inference protocols, and do not appear in the profile `protocol` field.

### Legacy protocol normalization

Existing profiles are not rewritten in the database. At load, validation, and pool boundaries:

- `openai` and `openai_compatible` normalize to `openai_chat`
- `anthropic` normalizes to `anthropic_messages`
- Unknown protocols, including `litellm`, `gemini`, and arbitrary strings, raise clear `invalid_profile` (HTTP 400) or `LLMError(kind="bad_request")` errors and never fall back silently to OpenAI Chat Completions.

`litellm` is not a selectable protocol and is not a mandatory runtime dependency. An external LiteLLM proxy or gateway server is supported through its OpenAI-compatible HTTP endpoint using `openai_chat` (or `openai_responses` if the gateway implements it). Other compatible gateways work the same way.

## 2. Protocol and capability matrix

| Protocol | Endpoint path | Auth header | Streaming format | Tools and tool_choice | Reasoning settings | Usage fields | Discovery endpoint |
|---|---|---|---|---|---|---|---|
| `openai_chat` | `{base}/chat/completions` | `Authorization: Bearer` if key set | SSE with `stream_options.include_usage`; falls back within protocol to no stream_options or non-stream on HTTP 400/404/405/501 | Native tools; `auto`/`required`/`none`/named `tool_choice` | `reasoning_effort` from `reasoning_effort` field (`low`/`medium`/`high`); `reasoning_content` and `<think>` extracted to `result.reasoning` | `prompt_tokens`, `completion_tokens`, `prompt_tokens_details.cached_tokens`, `cost` | `GET {base}/models` (Bearer), cursor pagination |
| `openai_responses` | `{base}/responses` (strips `/chat/completions` suffix if given) | `Authorization: Bearer` if key set | SSE typed events (`response.output_text.delta`, `response.completed`), one same-protocol non-stream fallback on 400/404/405/501 | Flat function tools; `auto`/`required`/`none`/named mapped; `store:false` default | `reasoning.effort` from `reasoning_effort`; summary text captured; `budget_tokens` rejected as unsupported on this adapter | `input_tokens`, `output_tokens`, `input_tokens_details.cached_tokens`, `output_tokens_details.reasoning_tokens` reported separately | `GET {base}/models` (same as chat) |
| `openai_completions` | `{base}/completions` | `Authorization: Bearer` if key set | SSE `choices[].text` | No native tools. Explicit prompt-based JSON tool mode when tools provided; forced/named `tool_choice` rejected pre-HTTP | Not supported; setting reasoning fields returns clear `bad_request` | `prompt_tokens`, `completion_tokens` | `GET {base}/models` |
| `anthropic_messages` | `{base}/messages` (`/v1/messages` on bare origin) | `x-api-key` + `anthropic-version: 2023-06-01` if key set | SSE `content_block_*`, `thinking_delta`, `input_json_delta`, `message_delta` with 400 non-stream fallback | Native `tool_use`/`tool_result`; `auto`/`any`/`none`/`tool` mapped from `auto`/`required`/`none`/named | `reasoning_budget_tokens` sets `thinking.budget_tokens` (requires `max_tokens` greater than budget and `temperature=1` or blank); signed `thinking` blocks replayed on later turns | `input_tokens`, `output_tokens`, `cache_read_input_tokens` | `GET {base}/v1/models` normalized; `x-api-key` header; `after_id` cursor pagination |
| `ollama_native` | `{base}/api/chat` (strips trailing `/v1` or `/api/*` suffixes) | Optional `Authorization: Bearer` for proxied Ollama | Newline-delimited JSON (NDJSON), not SSE; usage on final `done:true` | Native `tools`; `tool_choice` only `auto`/blank/`none` supported; `required`/named rejected pre-HTTP | `think: true` when reasoning fields set; blank leaves `think` omitted for Ollama default; `message.thinking` and inline `<think>` separated | `prompt_eval_count` (input), `eval_count` (output) | `GET {base}/api/tags` |

### Fallbacks and documented protocol defaults

When an optional profile field is blank (`None`) and no explicit request override is supplied, the field is omitted from the wire request so the inference server default applies, except where the protocol itself requires a value:

- `anthropic_messages` requires `max_tokens`. When blank, adapter uses documented fallback **4096** (existing Mendicant behavior).
- `openai_completions` on OpenAI-compatible servers commonly defaults to 16 tokens if omitted, so adapter uses documented fallback **1024** when blank.
- `context_window_k` blank means no local context-window estimate cap and no `options.num_ctx` override on Ollama native.
- `timeout_s` defaults to **300 seconds** across API schema, DB model default, runtime profiles, and UI form defaults (range 1 to 600 seconds).
- `max_concurrent` blank or `0` means **no Mendicant per-profile concurrency limit**. Positive integers enforce a per-profile cap (`max_concurrent` sanity range 0 to 10,000). This does not disable unrelated controls such as the deprecated single-active `max_running_tasks` setting (effective limit 1), engagement token/cost/time budgets, or rolling usage-window limits.

### Configuration precedence

Highest to lowest precedence for LLM call parameters:

1. **Explicit request override:** non-null arguments passed by the caller to `LLMProfilePool.complete(...)` (or `TurnRunner` per-call arguments).
2. **Role configuration override:** non-null `RoleConfig.temperature` or `RoleConfig.extra.max_tokens` explicitly set by the operator. Planner and decomposer previously injected a hardcoded `0.2` temperature fallback; that fallback was removed so a blank role temperature defers to the profile temperature.
3. **LLM profile configuration:** `max_tokens`, `temperature`, `context_window_k`, `reasoning_effort`, `reasoning_budget_tokens`, and `extra_params` stored on the profile.
4. **Protocol-required default:** documented adapter fallback (Anthropic `max_tokens` 4096, legacy completions `max_tokens` 1024).
5. **Inference server default:** omitted wire field.

Advanced `extra_params` JSON on the profile (or per-request) is merged into the outgoing body by each adapter, with profile extras applied before request-level extras. Reserved protocol keys (`model`, `messages`/`input`/`prompt`/`messages`, `stream`, and other adapter-owned keys) cannot be overridden and produce an explicit `bad_request` error.

## 3. Independent operations and credential reuse

Three operations are separate on the UI and API:

- **Discover Models:** `POST /api/llm-profiles/models` or `POST /api/llm-profiles/{id}/models`. Does not require `model` or a successful chat completion. Uses a 30-second discovery timeout independent of the profile's inference timeout. Returns `{ok, models: [{id, label, supports_tools, context_window}], model_ids, count, checked_at, error_redacted}` with errors redacted.
- **Test Connection:** `POST /api/llm-profiles/test` (takes current editor values, plus optional `profile_id` for stored-key reuse and `fetch_models` compatibility flag) or `POST /api/llm-profiles/{id}/test` for saved profiles (also accepts optional override body). Tests basic completion and tool-calling using the configured `timeout_s` (default 300 seconds, no longer hardcoded to 30 seconds). Editor Test Connection always sends the unsaved editor values rather than silently testing the stored row.
- **Test Capabilities:** `POST /api/llm-profiles/capabilities` or `POST /api/llm-profiles/{id}/capabilities`. Runs independent probes for model listing, streaming, tool calling, forced tool choice (where supported), and reasoning, returning tri-state `supported`/`unsupported`/`unknown` statuses with human-readable reasons. Never assumes model support from protocol support alone.

Stored encrypted API keys are reused on unsaved editor or per-card requests **only** when the target `base_url` and authentication configuration match the saved profile (and `clear_api_key` or `auth_method: none` is not set). If `base_url` or auth configuration differs and no explicit `api_key` or `api_key_env` is supplied, the backend returns HTTP 400 explaining that stored credentials are not reused for a changed endpoint.

## 4. Shared architecture and execution backends

`mendicant/inference/` contains protocol-agnostic types, registry, capability validation, HTTP/SSE/NDJSON helpers, and five adapters. Both orchestration pools use these adapters:

- `mendicant/llm/pool.py` (`LLMProfilePool` for TaskEngine, Chat, and Retest) retains role bindings, pool member ordering, pinned-profile no-failover semantics, engagement budget checks, cooldowns, `LLMCallRecord`/`LLMUsageEvent`/artifact persistence, and `llm.usage_recorded` events. Optional `reasoning_blocks` on `LLMCallResult` are preserved on assistant history by `TurnRunner` for signed thinking replay and ignored by adapters that do not use them.
- `mendicant/providers/pool.py` (`LLMProfilePool` for the agent framework) retains `PrioritySemaphore` priority ordering, exponential cooldowns, and rolling-window `UsageWindowTracker` limits. `LLMProfileSpec` has `protocol` separate from `provider` and `max_concurrent` default `0` (unlimited). The legacy `agents/llm.py` and `inference/bridge.py` adapters were retired; current HTTP inference uses `llm/pool.py` and the shared protocol adapters.

**Codex CLI and Claude Code** remain execution backends in `mendicant/providers/codex_cli.py` and `mendicant/providers/claude_code.py` (local CLI subprocesses with account sign-in and process lifecycle). They are not HTTP inference protocols and are intentionally excluded from profile `protocol` choices.

## 5. Security, SSRF, and Docker notes

- Removing the opt-in `local_only_llm` setting and the retired `global_concurrency` setting did **not** remove SSRF protections. Every inference, test, and discovery URL passes `validate_outbound_url` with loopback and RFC1918 addresses allowed and link-local, multicast, unspecified, userinfo credentials, and cloud metadata addresses (`169.254.169.254`, `fd00:ec2::/32`) forbidden. Clients use `follow_redirects=False` and verify TLS certificates by default.
- API keys are encrypted at rest with AEAD using per-profile AAD, registered for redaction (`register_secret_value`), and never returned plaintext by API responses or written into audit `diff` values. Gemini-style `?key=` query credentials are not used.
- Legacy `app_settings` rows `local_only_llm` and `global_concurrency` are harmless orphans in existing databases and are ignored (no data-destructive migration). Alembic migration `0005_inference_profiles` widens `protocol` to `String(32)`, adds `auth_method`, `reasoning_effort`, and `reasoning_budget_tokens`, backfills `auth_method` from existing auth columns, and leaves existing `protocol`, `timeout_s`, and `max_concurrent` values untouched.
- **Docker environment variables:** `api_key_env` is read by `os.environ.get` inside the server process. Under Docker Compose, host `.env` variables are only substituted into `docker-compose.yml` strings and are **not** automatically injected into the `app` container. To use env-var auth for a cloud key, pass it in `app.environment` (for example `- MY_KEY_VAR=${MY_KEY_VAR}`) and recreate the container, or use the encrypted stored API key field. Inside Docker containers, `127.0.0.1` refers to the container itself; for a model server on the Docker host use `http://host.docker.internal:<port>/v1` (already mapped on `app`), and for a remote model server on LAN use its LAN IP.
