# Setup

Mendicant `0.2.0a1` stores all runtime state in a single **SQLite** database
in WAL mode. No external database server is required.

> Only run Mendicant against systems you own or are explicitly authorized to
> test. Read [Authorization](authorization.md) and the
> [Threat model and boundaries](../SECURITY.md) first.

## Prerequisites (Docker Compose, recommended)

- Linux host with Docker Engine 24+ and Docker Compose v2
  (`docker compose version`). HTTPS mode needs Docker Compose **2.24.4+**.
- Permission to run Docker (`docker info` succeeds for your user or via sudo).
- Outbound internet access during image builds for base images, Python/npm
  packages, and pinned tools (`nuclei`, `httpx`, `asnmap`, Censys).

## HTTP install with `install.sh`

```bash
./install.sh
```

The installer:

1. Generates `.env` at mode `0600` with random `MENDICANT_SECRET_KEY`,
   `MENDICANT_INTERNAL_TOKEN`, and `MENDICANT_SANDBOX_TOKEN` if `.env` does not
   exist. Keeps an existing `.env` unless `--reconfigure-env` is passed.
2. Builds `mendicant/sandbox` with `docker/Dockerfile.sandbox`, then builds
   the `app`, `proxy`, and `sandbox-manager` Compose images.
3. Runs `docker compose up -d` and waits for `/api/ready` (up to 600 seconds).
4. Prints the one-time setup token. It also remains in `/data/setup_token.txt`
   inside the `app` container until setup completes.

Open `http://127.0.0.1:8787/setup` and create the admin account. Once an admin
exists, the token file is deleted.

Useful options (`./install.sh --help`):

```bash
./install.sh --bind-host 192.168.1.50 --public-origin http://192.168.1.50:8787
./install.sh --port 9000 --tag 0.2.0a1
./install.sh --skip-build
```

Backup `.env` securely. `MENDICANT_SECRET_KEY` encrypts stored LLM/MCP secrets
and must stay unchanged across restarts and upgrades. Avoid
`--reconfigure-env` on an existing install because it regenerates that key.

## HTTPS install with `install-https.sh`

```bash
# Auto-detect host IPv4 and use Caddy internal CA (LAN/lab use):
./install-https.sh

# Public domain with public ACME certificate:
./install-https.sh --domain mendicant.example.com --mode public --bind-host 0.0.0.0

# Specific IP with Caddy internal CA:
./install-https.sh --domain 192.168.1.50 --mode internal --bind-host 0.0.0.0
```

`install-https.sh` uses `scripts/prepare_https.py` to render a Caddyfile and
HTTPS environment values under `.mendicant-https/`. It requires Compose
2.24.4+ so the direct `app` host port can be removed with `!reset`. Caddy
listens on ports 80 and 443 by default. Full certificate and firewall details
are in [HTTPS reverse proxy](https-reverse-proxy.md).

## Host Python install (pipx or pip)

For host API/fixture development without the Compose sandbox stack. See the
[README host install section](../../README.md#host-python-install-pipx-or-pip-api-fixture-or-dev-use)
for sandbox and `web/dist` caveats.

Hash-locked venv install:

```bash
python3.12 -m venv .venv
.venv/bin/pip install --require-hashes -r requirements.lock
.venv/bin/pip install --no-deps .
```

Or use `./install-pipx.sh` (requires `pipx`; installs via pip's normal
resolver from `pyproject.toml`).

Build the browser console once from this directory:

```bash
(cd web && npm ci && npm run build)
export MENDICANT_WEB_DIST="$PWD/web/dist"
```

Run:

```bash
mendicant serve --db /path/to/mendicant.db
# or default DB under ~/.local/share/mendicant:
mendicant serve
```

Read the setup token from `setup_token.txt` in the database directory, open
`/setup`, and create the admin password.

### Reset a lost setup token before admin setup

Works once the server has initialized the database schema:

```bash
# Compose:
docker compose exec -T app mendicant admin reset-setup-token --db /data/mendicant.db --json

# Host Python:
mendicant admin reset-setup-token --db /path/to/mendicant.db --json
```

The new token is written to `setup_token.txt` in that database directory.

## First-run configuration checklist

1. Log in and open **Settings** to configure LLM profiles (base URL, model,
   API key). Test the connection and apply pool reload if prompted.
2. Configure engagement scope (allowed CIDRs/domains, denied targets) before
   starting an assessment.
3. Create an assessment in the wizard: creation saves a draft only. Press
   **Start** explicitly when ready.

## Fixture mode

```bash
mendicant admin setup-fixture --json
mendicant serve --fixture
```

Runs against a separate fixture SQLite database with local fixtures and no
fleet or MCP background processes. Default fixture path is
`~/.local/share/mendicant/fixture.db` (`MENDICANT_FIXTURE_DB` overrides).

## Upgrading an existing Compose deployment

1. Pause active assessments and take an online backup (Settings or
   `POST /api/system/backup`).
2. Preserve `.env` (especially `MENDICANT_SECRET_KEY`), Compose project name,
   and Docker volumes.
3. Update the source tree to the new version and run:

   ```bash
   docker compose up -d --build
   docker compose ps
   ```

4. Check `GET /api/ready` returns 200 and verify login, tasks, findings, and
   evidence load. Startup backs up the SQLite database before applying
   pending migrations. Restore from backup for rollback rather than running
   Alembic downgrade.

## Legacy TUI JSON files

Older TUI `credentials.json`, `settings.json`, and session files are never
read by the server. Export a redacted archive manually with
`python3 scripts/export_legacy_json.py` (flags shown via `--help`).
