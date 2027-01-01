#!/usr/bin/env bash
# Mendicant production Compose installer (M2, PRD G1 and Section 11).
#
# - Checks Docker Engine and Compose v2.
# - Generates a fresh .env with independent random secrets (0600) if absent.
# - Builds the 4 images (app, proxy, sandbox-manager, sandbox toolbox).
# - Runs `docker compose up -d` and waits for /api/ready within 600s (10 min).
# - Prints the one-time setup token to the terminal ONLY (never writes it to a file).
#
# Usage: ./install.sh [--skip-build] [--tag TAG] [--reconfigure-env]
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT_DIR"

SKIP_BUILD=0
FORCE_ENV=0
TAG_OVERRIDE=""

_env_file_value() {
  python3 - "$1" <<'PYENV'
from pathlib import Path
import sys

key = sys.argv[1]
value = ""
path = Path(".env")
if path.is_file():
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if line.startswith(key + "="):
            value = line.split("=", 1)[1]
if len(value) >= 2 and value[0] == value[-1] and value[0] in ("\"", "'"):
    value = value[1:-1]
print(value)
PYENV
}

EXISTING_PORT="$(_env_file_value MENDICANT_PORT)"
EXISTING_BIND="$(_env_file_value MENDICANT_BIND_HOST)"
EXISTING_PUBLIC="$(_env_file_value MENDICANT_PUBLIC_ORIGIN)"
PORT="${MENDICANT_PORT:-${EXISTING_PORT:-8787}}"
BIND_HOST="${MENDICANT_BIND_HOST:-${EXISTING_BIND:-127.0.0.1}}"
PUBLIC_ORIGIN="${MENDICANT_PUBLIC_ORIGIN:-$EXISTING_PUBLIC}"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --skip-build) SKIP_BUILD=1; shift ;;
    --reconfigure-env) FORCE_ENV=1; shift ;;
    --bind-host) BIND_HOST="${2:-}"; [[ -n "$BIND_HOST" ]] || { echo "error: --bind-host requires an IPv4 address" >&2; exit 2; }; shift 2 ;;
    --public-origin)
      [[ $# -ge 2 ]] || { echo "error: --public-origin requires a value (use empty string to clear)" >&2; exit 2; }
      PUBLIC_ORIGIN="$2"
      shift 2
      ;;
    --tag) TAG_OVERRIDE="${2:-}"; [[ -n "$TAG_OVERRIDE" ]] || { echo "error: --tag needs a value" >&2; exit 2; }; shift 2 ;;
    -h|--help)
      echo "Usage: $0 [--skip-build] [--tag TAG] [--reconfigure-env] [--bind-host IPv4] [--public-origin URL]"
      exit 0
      ;;
    *) echo "error: unknown argument '$1'" >&2; exit 2 ;;
  esac
done

python3 - "$BIND_HOST" "$PUBLIC_ORIGIN" "$PORT" <<'PYVALID'
import ipaddress
import sys
from urllib.parse import urlsplit

bind_host, public_origin, raw_port = sys.argv[1], sys.argv[2], sys.argv[3]
try:
    port = int(raw_port)
    if not 1 <= port <= 65535:
        raise ValueError
except ValueError:
    raise SystemExit("error: MENDICANT_PORT must be an integer in 1..65535")
try:
    parsed_ip = ipaddress.ip_address(bind_host)
    if parsed_ip.version != 4:
        raise ValueError
except ValueError:
    raise SystemExit("error: MENDICANT_BIND_HOST must be an IPv4 address, for example 127.0.0.1, 192.168.1.50, or 0.0.0.0")

if public_origin:
    try:
        u = urlsplit(public_origin)
        if public_origin != public_origin.strip() or u.scheme not in ("http", "https") or not u.hostname:
            raise ValueError("invalid scheme or host")
        _ = u.port
        if u.username or u.password or u.query or u.fragment or u.path not in ("", "/"):
            raise ValueError("credentials, path, query, and fragment are not allowed")
        if u.hostname in ("0.0.0.0", "::"):
            raise ValueError("wildcard address cannot be a browser public origin")
    except ValueError as exc:
        raise SystemExit(f"error: invalid MENDICANT_PUBLIC_ORIGIN ({exc}); use scheme://host[:port] without a path")
PYVALID

BIND_HOST="$(python3 -c 'import ipaddress,sys; print(ipaddress.ip_address(sys.argv[1]))' "$BIND_HOST")"
if [[ "$BIND_HOST" == "0.0.0.0" ]]; then
  HEALTH_HOST="127.0.0.1"
else
  HEALTH_HOST="$BIND_HOST"
fi

command -v docker >/dev/null 2>&1 || { echo "error: docker CLI is required" >&2; exit 1; }
if ! docker compose version >/dev/null 2>&1; then
  echo "error: Docker Compose v2 ('docker compose') is required" >&2
  exit 1
fi
docker info >/dev/null 2>&1 || { echo "error: Docker daemon is not reachable (check permissions / group)" >&2; exit 1; }

detect_docker_gid() {
  local sock="/var/run/docker.sock"
  if [[ -S "$sock" || -e "$sock" ]]; then
    stat -c %g "$sock" 2>/dev/null || stat -f %g "$sock" 2>/dev/null || echo 0
  else
    echo 0
  fi
}

DOCKER_GID_DETECTED="$(detect_docker_gid)"

if [[ ! -f .env || "$FORCE_ENV" -eq 1 ]]; then
  umask 077
  SECRET_KEY="$(python3 -c 'import secrets; print(secrets.token_urlsafe(36))')"
  INTERNAL_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
  SANDBOX_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
  TAG_VAL="${TAG_OVERRIDE:-0.2.0a1}"
  cat > .env <<EOF
MENDICANT_TAG=${TAG_VAL}
MENDICANT_PORT=${PORT}
MENDICANT_BIND_HOST=${BIND_HOST}
MENDICANT_PUBLIC_ORIGIN=${PUBLIC_ORIGIN}
MENDICANT_SANDBOX_IMAGE=mendicant/sandbox:${TAG_VAL}
MENDICANT_SECRET_KEY=${SECRET_KEY}
MENDICANT_INTERNAL_TOKEN=${INTERNAL_TOKEN}
MENDICANT_SANDBOX_TOKEN=${SANDBOX_TOKEN}
DOCKER_GID=${DOCKER_GID_DETECTED}
MENDICANT_CONTROL_NET_CIDRS=
MENDICANT_PROXY_SSL_INSECURE=0
EOF
  chmod 600 .env
  echo "Generated .env with fresh random secrets (mode 0600)."
else
  echo "Using existing .env (pass --reconfigure-env to regenerate secrets)."
  # Refresh DOCKER_GID if currently missing from .env.
  if ! grep -q '^DOCKER_GID=' .env; then
    printf 'DOCKER_GID=%s\n' "$DOCKER_GID_DETECTED" >> .env
  fi
  TAG_VAL="$(_env_file_value MENDICANT_TAG)"
  TAG_VAL="${TAG_OVERRIDE:-${TAG_VAL:-0.2.0a1}}"
fi

if [[ -n "$TAG_OVERRIDE" ]]; then
  export MENDICANT_TAG="$TAG_OVERRIDE"
  SANDBOX_IMAGE="mendicant/sandbox:${TAG_OVERRIDE}"
  # Ensure sandbox image reference matches tag override for this invocation.
  if grep -q '^MENDICANT_SANDBOX_IMAGE=' .env; then
    sed -i.bak "s|^MENDICANT_SANDBOX_IMAGE=.*|MENDICANT_SANDBOX_IMAGE=${SANDBOX_IMAGE}|" .env && rm -f .env.bak
  fi
else
  SANDBOX_IMAGE="$(_env_file_value MENDICANT_SANDBOX_IMAGE)"
  SANDBOX_IMAGE="${SANDBOX_IMAGE:-mendicant/sandbox:0.2.0a1}"
fi

python3 - .env "$BIND_HOST" "$PUBLIC_ORIGIN" "$PORT" <<'PYPERSIST'
from pathlib import Path
import sys

path = Path(sys.argv[1])
updates = {"MENDICANT_PORT": sys.argv[4], "MENDICANT_BIND_HOST": sys.argv[2], "MENDICANT_PUBLIC_ORIGIN": sys.argv[3]}
lines = path.read_text(encoding="utf-8").splitlines()
seen = set()
out = []
for line in lines:
    if "=" in line and not line.lstrip().startswith("#"):
        key = line.split("=", 1)[0]
        if key in updates:
            out.append(f"{key}={updates[key]}")
            seen.add(key)
            continue
    out.append(line)
for key, value in updates.items():
    if key not in seen:
        out.append(f"{key}={value}")
path.write_text("\n".join(out) + "\n", encoding="utf-8")
PYPERSIST
chmod 600 .env

START_TS="$(date +%s)"

if [[ "$SKIP_BUILD" -eq 0 ]]; then
  echo "== Building sandbox toolbox image: ${SANDBOX_IMAGE} =="
  docker build -f docker/Dockerfile.sandbox -t "$SANDBOX_IMAGE" .
  echo "== Building app, proxy, and sandbox-manager images =="
  docker compose build
fi

echo "== Starting Compose stack =="
docker compose up -d

echo "== Waiting for /api/ready (timeout 600s) =="
DEADLINE=$(( $(date +%s) + 600 ))
READY=0
while [[ $(date +%s) -lt "$DEADLINE" ]]; do
  CODE="$(curl -s -o /dev/null -w '%{http_code}' --max-time 4 "http://${HEALTH_HOST}:${PORT}/api/ready" || true)"
  if [[ "$CODE" == "200" ]]; then
    READY=1
    break
  fi
  sleep 2
done

END_TS="$(date +%s)"
ELAPSED=$(( END_TS - START_TS ))

if [[ "$READY" -ne 1 ]]; then
  echo "error: Mendicant did not become ready within 600s" >&2
  docker compose ps >&2 || true
  exit 1
fi

ACCESS_URL="${PUBLIC_ORIGIN:-http://${BIND_HOST}:${PORT}}"
echo "Mendicant is ready at ${ACCESS_URL} (published on ${BIND_HOST}:${PORT}, elapsed ${ELAPSED}s, gate target < 600s)."
if [[ "$BIND_HOST" != "127.0.0.1" && -z "$PUBLIC_ORIGIN" ]]; then
  echo "NOTE: direct IP sign-in is enabled for non-loopback publishing. Set MENDICANT_PUBLIC_ORIGIN for DNS names or HTTPS reverse proxies."
fi
echo "== One-time setup token (shown once on terminal; file is deleted after setup) =="
if docker compose exec -T app test -f /data/setup_token.txt >/dev/null 2>&1; then
  docker compose exec -T app cat /data/setup_token.txt
  echo
else
  echo "(Setup token file absent: admin account may already be configured.)"
fi
