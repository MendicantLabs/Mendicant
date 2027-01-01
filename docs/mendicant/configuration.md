# Configuration

## Server bind and database settings (M0)

`mendicant serve` (also the default when you run `mendicant` with no
subcommand) is configured by CLI flags and environment variables:

| Setting | Flag | Environment variable | Default |
|---|---|---|---|
| Bind host | `--host` | `MENDICANT_HOST` | `127.0.0.1` |
| Bind port | `--port` | `MENDICANT_PORT` | `8787` |
| SQLite database | `--db` | `MENDICANT_DATABASE_URL` or `MENDICANT_DB` | `<default_data_dir>/mendicant.db` (or `MENDICANT_DB_PATH`) |
| Fixture database | `--fixture` | `MENDICANT_FIXTURE_DB` (path override) | `<default_data_dir>/fixture.db` when `--fixture` without `--db` |
| Log level | `--log-level` | `MENDICANT_LOG_LEVEL` | `INFO` |

Security and process guards:

- Non-loopback hosts are refused unless `--allow-remote-bind` is passed
  explicitly. Keep loopback binding unless you place an authenticated TLS
  reverse proxy and network controls in front.
- `WEB_CONCURRENCY` and `UVICORN_WORKERS` must be unset or `"1"`. Any other
  value causes immediate exit with code 2.
- A `flock` on `<db_dir>/.mendicant.lock` prevents two Mendicant processes
  from serving the same database directory concurrently.

## Model profiles, API keys, and `llm_profiles`

API keys and model settings belong in SQLite `llm_profiles` (managed via SQL
or environment profiles) with secret values referenced from environment
variables. Mendicant does **not** read `credentials.json` from
`~/.config/mendicant` or any legacy JSON credential store. The retired
`CredentialStore`, `PreferencesStore`, and `SessionStore` classes were
removed in M0. If you have old files, export them manually and read-only with
`python3 scripts/export_legacy_json.py` (see [setup.md](setup.md)).

## Offline `ConfigManager` document validation

For `mendicant admin validate-config` and `ConfigManager` document helpers, a
versioned JSON document can be checked at `~/.config/mendicant/config.json`
(override path with `MENDICANT_CONFIG`). `mendicant serve` does not use this file
for runtime execution; production execution profiles live in SQL `llm_profiles`.

Validate a candidate document offline before use:

```bash
mendicant admin validate-config ~/.config/mendicant/config.json
```

Example document (never put raw API keys here; use `api_key_env` names):

```json
{
  "version": 1,
  "profiles": [
    {
      "id": "local-ollama",
      "name": "Local Ollama Native",
      "provider": "ollama",
      "protocol": "ollama_native",
      "model": "your-model-name",
      "base_url": "http://127.0.0.1:11434",
      "max_concurrent": 0,
      "timeout_s": 120.0
    }
  ],
  "scope": {
    "allowed_networks": ["10.10.10.0/24"],
    "allowed_domains": ["corp.lab"],
    "denied_targets": ["10.10.10.1"]
  },
  "usage_limits": {
    "max_calls_per_window": 200,
    "window_s": 3600,
    "max_cost_usd_per_window": 25.0
  },
  "admin": {"log_level": "INFO"}
}
```

- `profiles`: `id`, `name`, `provider`, and `model` are required strings.
  `id` allows letters, digits, underscore, dot, dash and must be unique.
  `base_url` (http/https) and `api_key_env` (environment variable NAME, not
  the key itself) are optional per spec; secrets never live in this file.
- `scope` (optional): `allowed_networks` (CIDRs), `allowed_domains`
  (suffixes), `denied_targets` (explicit blocks win). Defaults to
  `127.0.0.0/8` when omitted.
- `usage_limits`: exact keys `max_calls_per_window` (integer >= 0),
  `max_cost_usd_per_window` (number >= 0), and `window_s` (seconds > 0).
  At least one ceiling must be non-zero.
- `admin.log_level`: DEBUG, INFO, WARNING or ERROR.

The current engine and APIs read profiles from SQL `llm_profiles` and expose
LLM and MCP management in the React settings pages. Encrypted API credentials
remain in the profile records and are not echoed by APIs. The old Textual
console and its slash commands (`/config`, `/mcp`, `/skills`) were removed.

## Environment variables

- `MENDICANT_DATABASE_URL`, `MENDICANT_DB`: SQLite DSN (`sqlite+aiosqlite://...`).
- `MENDICANT_DB_PATH`: default SQLite file path when no URL is given.
- `MENDICANT_DATA_DIR`: base data directory (default `~/.local/share/mendicant`).
- `MENDICANT_FIXTURE_DB`: fixture SQLite path override for `--fixture`.
- `MENDICANT_HOST`, `MENDICANT_PORT`, `MENDICANT_LOG_LEVEL`: `serve` defaults.
- `MENDICANT_CONFIG`: optional `ConfigManager` validation document path.
