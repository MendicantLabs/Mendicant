# Milestone 2 local verification runbook (Docker host)

M2's code, non-Docker tests, real loopback MITM proxy tests (HTTP and HTTPS), and
minimal-image simulations are verified. The **L4 real-Docker exit gates** could
not run in the build environment because it has no Docker daemon.

> **Status update (PRD rev 1.3.1):** An external agent ran this package on a real Docker host. Gate 3A and the 3 topology tests passed, but Gate 3B failed 7 tests and the live smoke failed with HTTP 409 (`sandbox_not_running`) because the sandbox entrypoint tried to drop privileges with `gosu` under `cap_drop: ALL`. Rev 1.3.1 fixes container non-root startup, named volume ownership via `Mounts`, exec CA env defaults, double `exec_start`, and the L4 `exec_sidecar` double-JSON and keepalive-reuse bugs. L4 and Step 4 still need a passing `10 passed, 0 skipped` and smoke `ok: true` run on a Docker host before M2 is complete. In Run 3 on `9bdf016`, Step 4 smoke passed 15/15 again and L4 reached 9/10 with the 10th failing only on a test snippet missing an import; the agent verified the exact two test fixes green on the host (400 passed Gate 3A and 10 passed L4 on real Docker). Run 4 ships those two test fixes unmodified for an official confirmation run. Earlier: Run 2 on commit `d65144b`, Step 4 live smoke passed 15/15 and 6/10 L4 tests passed (including containment and HTTPS MITM); the remaining 4 L4 failures and 1 Python 3.14 test failure were fixed in rev 1.3.2 and await Run 3 verification. Follow this
runbook on a **Linux machine with Docker Engine and Compose v2** to prove them.

Nothing here touches an existing repo `.env` or any Mendicant instance you already
run: L4 tests use a random `COMPOSE_PROJECT_NAME` (`m2l4<6 hex>`), a random free
loopback port, and a temporary `--env-file` outside the repo.

## 1. Prerequisites

- Linux host with **Docker Engine 24+** and **Docker Compose v2** (`docker compose version`).
  Your user must be able to run `docker info` without errors (in the `docker` group
  or root). Rootless Docker is not the tested target.
- **Python 3.12 or 3.13** on the host (for the host-side pytest L4 driver).
- **Node 20+ (22 recommended) and npm** if you run the full `scripts/ci_local.sh`
  wrappers (the L4 tests run directly without Node via `pytest tests_l4/`).
- Internet access during image builds: apt packages from Debian bookworm including
  `fping`, pinned `nuclei`, `httpx`, and `asnmap` releases from GitHub (SHA-256
  verified against official checksums), isolated Censys 2.3.0 wheel and hash-locked
  dependencies, npm packages, pip lockfiles, and Docker Hub base images.

## 2. Create a host Python environment for tests

```bash
python3 -m venv .venv-m2
.venv-m2/bin/pip install --upgrade pip
.venv-m2/bin/pip install -e ".[dev]" "mitmproxy>=12,<13"
```

The L4 suite uses only the host `docker` CLI (`subprocess`), `httpx`, `cryptography`,
`pytest`, and stdlib (so L4 alone works with just `.[dev]`). Adding
`mitmproxy>=12,<13` to the host venv is needed for the default `pytest tests/`
suite and `ci_local.sh` fast tier, which include real loopback HTTP and HTTPS
mitmproxy tests. Those suites expect zero skipped tests at the current release's
test count. L4 does not require the Docker Python SDK on the host.

## 3. Choose how to run the gates

### Option A: L4 real-Docker suite only (fastest path to L4, no Node needed)

```bash
.venv-m2/bin/python -m pytest tests_l4/ -v
```

**12 tests, zero skips allowed.** The suite fails rather than skips if Docker is
missing or a prerequisite fails. Expect roughly **5 to 20 minutes** on the first
run depending on bandwidth and CPU (it builds all 4 Docker images including apt
tool packages and `npm ci` inside the app build). Subsequent runs with cached
layers are much faster. The current 12-test L4 count has not yet been observed on
a Docker host in this build environment.

What the 12 tests prove on real Docker:

- `test_l4_01_install_and_topology.py` (3 tests):
  - Stack becomes healthy; all three services run as non-root `10001`, with
    `read_only` root filesystems and `no-new-privileges`.
  - Only `app` publishes a port and only on `127.0.0.1`; `proxy` and
    `sandbox-manager` publish **zero** host ports. `sandbox-manager` is attached
    **only** to `control-net` (`internal=True`), and `app` never mounts
    `docker.sock` or `proxy-data`.
  - CA private key `mitmproxy-ca.pem` exists only inside `proxy` at mode `0600`;
    no CA private key anywhere in `app`; `GET /api/proxy/ca.crt` returns only the
    public cert.
  - Proxy control API (`8791`) answers with auth on `ingest-net` (`proxy-ingest`)
    and is **unreachable** on proxy's `public-egress-net` IP.
  - `install.sh` run from a clean copied checkout brings a second isolated stack
    to `/api/ready` in **under 600 seconds (< 10 min gate)** with `.env` at `0600`
    and independent random secrets.
- `test_l4_02_sandbox_guardrails.py` (2 tests):
  - Image allowlist, `privileged`, `cap_add`, host bind mounts, and `network_mode=host`
    overrides all rejected before container creation.
  - Inside a real sandbox: `id -u` is `10001`, `/etc` is read-only, `/workspace` is
    writable, `cwd` outside `/workspace` rejected, `169.254.169.254` unreachable.
  - Sandboxes cannot reach `sandbox-manager` (`control-net`) or `app` (`ingest-net`).
  - `stop` keeps container and volume and blocks exec with 409; `start` restores
    non-root exec. Volume removal only ever happens on labeled `mendicant.managed`
    volumes. Orphan reconciliation removes an orphan container for an unknown SQL
    task while leaving another `instance_id`'s container untouched.
- `test_l4_03_proxy_containment_and_mitm.py` (3 tests):
  - **`proxy_only` zero-hit canary:** out-of-scope HTTP canary counter stays at zero
    across direct curl, raw Python socket connect, proxy `http` request (proxy 403),
    proxy HTTPS `CONNECT` block, and metadata requests. `proxy_only` bridge has
    `internal=True` and sandbox has **no default route**.
  - **In-scope capture and attribution:** in-scope HTTP via proxy returns 200, is
    pushed over `ingest-net` to `/internal/traffic/ingest`, and appears in
    `GET /api/traffic` with `engagement_id == task_id`. Forged `X-Mendicant-Task` and
    `X-Forwarded-For` headers never change attribution and increment
    `attribution_anomalies`.
  - **HTTPS MITM with container CA trust:** `curl` inside the sandbox verifies the
    proxy's certificate against the combined CA bundle `/tmp/mendicant-ca/ca-certificates.crt` (`SSL_CERT_FILE`/`CURL_CA_BUNDLE` set on every exec) **without `-k`**
    and decrypts HTTPS to the lab canary; proxy captures the HTTPS plaintext flow
    with `scheme='https'` into the traffic DB. No CA private key in the sandbox.
  - **`bridge_egress` mode:** bridge has NAT (`internal=False`) and sandbox has a
    default route, honest badge `"Policy gate (bash can bypass network scope)"`
    returned by the API, and `PolicyGate` blocks out-of-scope `http_request`,
    explicit out-of-scope `bash` URLs, and metadata IPs (even when scope includes a
    link-local CIDR).
- `test_l4_04_backup_restore_and_crash.py` (2 tests):
  - Host `backup.sh` -> mutate -> `POST /api/system/restore` (and `restore.sh` host
    wrapper offline path) with blob SHA-256 equality and DB integrity checks.
  - `docker kill` (SIGKILL) of the `app` container mid-work followed by restart:
    task reaches `interrupted`, intent reaches `interrupted`, and state stays
    `interrupted` with zero auto-resume over a 5s observation window.
- `test_l4_05_tool_readiness.py` (2 tests, M6 addition):
  - Every manifest executable is present under non-root UID `10001` in both
    `bridge_egress` and `proxy_only` containers with read-only root filesystems.
    Censys isolated package metadata reports version 2.3.0. Raw ICMP socket creation
    succeeds in `bridge_egress` with `NET_RAW` and fails in `proxy_only` without it,
    without sending packets to any target.
  - Explicit live readiness and `list_tool_defs` checks compare advertised agent
    schemas to ready tools. Raw tools are excluded in `proxy_only`, Censys is not
    advertised without credentials, and readiness reports contain no secret values.

### Option B: `ci_local.sh` wrappers

```bash
# Fast tier only (no Docker needed):
MENDICANT_PYTHON="$PWD/.venv-m2/bin/python" sh scripts/ci_local.sh

# Fast tier + L4 real-Docker M2 exit gates (exits 0 only if BOTH pass with zero skips):
MENDICANT_PYTHON="$PWD/.venv-m2/bin/python" sh scripts/ci_local.sh --with-docker
```

`./scripts/ci_local.sh --full` runs the fast tier, L4 real-Docker tests, the full
L6 Playwright matrix (Chromium plus Firefox/WebKit smoke), and the Lighthouse
accessibility gate. It exits non-zero if any required check fails, is unavailable,
or skips tests.

## 4. Manual smoke test with the real Compose stack

```bash
./install.sh
# Output ends with http://127.0.0.1:8787 and a one-time setup token.
# Create the admin account via POST /api/setup or Swagger UI at /api/docs.
curl -s http://127.0.0.1:8787/api/ready
curl -s http://127.0.0.1:8787/api/health
```

With `install.sh` running:
- `.env` is created with mode `0600` and independent random secrets. Re-running
  `./install.sh` keeps `.env` (pass `--reconfigure-env` to regenerate secrets).
- Note `install.sh` builds sandbox image tag `mendicant/sandbox:0.2.0a1` (or `--tag`).
- In Compose `mendicant serve` runs with `--allow-remote-bind` **inside the app
  container**. Host publishing defaults to `127.0.0.1:8787` via
  `MENDICANT_BIND_HOST`, but operators can explicitly select a specific host IPv4
  or `0.0.0.0`. L4 leaves `MENDICANT_BIND_HOST` unset so its own isolation assertions
  continue to require loopback-only bindings.

### Choosing a network mode for a task

- `bridge_egress` (default): NAT outbound bridge so raw SYN scans (`nmap -sS`,
  `masscan`) and non-proxy-aware tools work. HTTP clients get `HTTP_PROXY` pointing
  at the task's scoped MITM listener. Scope is enforced by the policy gate and the
  proxy for proxied protocols; raw `bash` sockets can bypass network scope. The API
  reports badge `"Policy gate (bash can bypass network scope)"`.
- `proxy_only`: `internal=True` bridge with no external gateway route. All outbound
  traffic must go through the task's MITM proxy listener which enforces scope ACLs
  on HTTP and CONNECT. Badge `"Network-contained (proxy only)"`. Choose this for
  strict client scopes and sensitive engagements.

### Backup and restore manually

```bash
./backup.sh --out-dir ./backups
./restore.sh --archive ./backups/mendicant-backup-<...>.zip --yes
```

Details in [backup.md](backup.md).

## 5. Operator API additions in M2

- `POST /api/tasks/{id}/sandbox/ensure`: provisions (or reuses) the task's Docker
  sandbox, bridge, workspace volume, and MITM listener. Useful to retry after a
  failed provision without starting planner loops.
- `POST /api/tasks/{id}/sandbox/stop`: stops the sandbox container, keeps volume.
- `GET /api/proxy/ca.crt` and `GET /api/traffic/ca-cert`: download public CA PEM.
- `GET /api/proxy/status`: proxy listener count, `attribution_anomalies`, spool
  counters (`dropped_flows`, `spool_files`, `spool_bytes`, `deadlettered_flows`).
- `POST /api/system/restore`: verified online restore (`confirm: true`).

## 6. Troubleshooting and cleanup

- **Check stack logs:** `docker compose logs --tail 100 app proxy sandbox-manager`
  (logs never contain LLM keys, setup tokens after setup, or internal tokens).
- **Task stuck in `failed` with `status_reason='sandbox_provision_failed'`:**
  inspect `sandbox-manager` logs; usually sandbox image not built/tagged as in
  `.env` or proxy container not on task bridge. Rebuild sandbox image then call
  `POST /api/tasks/{id}/sandbox/ensure`.
- **Proxy traffic not appearing in `/api/traffic`:** check `GET /api/proxy/status`
  `spool.pending_files` and `spool.dropped_flows`. `dropped_flows > 0` means ingest
  was unreachable long enough to exceed the spool cap (default 2 GiB) and oldest
  batches were dropped, never silently (the counter increments).
- **Leftover L4 resources after Ctrl-C:** L4 project names start with `m2l4`.
  List with `docker ps -a --filter "label=com.docker.compose.project"` and for any
  `m2l4*` project run `docker compose -p <project> down -v`. Dynamic task
  containers carry label `mendicant.task_id=<uuid>`; L4 teardown removes only the
  task IDs it created.
- **Important lab-only env var:** L4 sets `MENDICANT_PROXY_SSL_INSECURE=1` inside its
  own isolated env file so mitmproxy can connect to a self-signed HTTPS canary.
  Never set `MENDICANT_PROXY_SSL_INSECURE=1` in a real production `.env`.
