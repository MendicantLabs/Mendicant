#!/usr/bin/env bash
# Install and run Mendicant behind Caddy with HTTPS-only external access.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT_DIR"

DOMAIN="${MENDICANT_HTTPS_DOMAIN:-}"
TLS_MODE="${MENDICANT_TLS_MODE:-}"
BIND_HOST="${MENDICANT_HTTPS_BIND_HOST:-0.0.0.0}"
HTTPS_PORT="${MENDICANT_HTTPS_PORT:-443}"
HTTP_PORT="${MENDICANT_HTTP_PORT:-80}"
EDGE_SUBNET="${MENDICANT_HTTPS_EDGE_SUBNET:-192.168.250.0/24}"
SKIP_BUILD=0
RENDER_ONLY=0
STOP_ONLY=0
PROJECT_OVERRIDE=""

usage() {
  cat <<'EOF'
Usage: ./install-https.sh [options]

Options:
  Env vars: MENDICANT_HTTPS_DOMAIN, MENDICANT_TLS_MODE, MENDICANT_HTTPS_BIND_HOST,
            MENDICANT_HTTPS_PORT, MENDICANT_HTTP_PORT, MENDICANT_HTTPS_EDGE_SUBNET.

  --domain DOMAIN         DNS name or IP address served by Caddy.
                          Default: auto-detected host IPv4 (or localhost).
  --mode MODE             auto, internal, or public (default: auto).
                          auto uses Caddy local CA for IPs/localhost/.lan names,
                          and public ACME for regular public DNS names.
  --bind-host IPv4        Host interface for Caddy (default: 0.0.0.0).
  --https-port PORT       External HTTPS port (default: 443).
  --http-port PORT        External redirect port (default: 80).
  --edge-subnet CIDR      Dedicated Caddy-to-app bridge subnet (default: 192.168.250.0/24).
  --project-name NAME     Compose project name (also COMPOSE_PROJECT_NAME).
  --skip-build            Reuse existing Mendicant images.
  --render-only           Render Caddyfile and environment without Docker.
  --stop                  Stop HTTPS Compose services, keeping named volumes/certs.
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --domain) [[ $# -ge 2 ]] || { echo "error: --domain needs a value" >&2; exit 2; }; DOMAIN="$2"; shift 2 ;;
    --mode) [[ $# -ge 2 ]] || { echo "error: --mode needs a value" >&2; exit 2; }; TLS_MODE="$2"; shift 2 ;;
    --bind-host) [[ $# -ge 2 ]] || { echo "error: --bind-host needs a value" >&2; exit 2; }; BIND_HOST="$2"; shift 2 ;;
    --https-port) [[ $# -ge 2 ]] || { echo "error: --https-port needs a value" >&2; exit 2; }; HTTPS_PORT="$2"; shift 2 ;;
    --http-port) [[ $# -ge 2 ]] || { echo "error: --http-port needs a value" >&2; exit 2; }; HTTP_PORT="$2"; shift 2 ;;
    --edge-subnet) [[ $# -ge 2 ]] || { echo "error: --edge-subnet needs a value" >&2; exit 2; }; EDGE_SUBNET="$2"; shift 2 ;;
    --project-name) [[ $# -ge 2 ]] || { echo "error: --project-name needs a value" >&2; exit 2; }; PROJECT_OVERRIDE="$2"; shift 2 ;;
    --skip-build) SKIP_BUILD=1; shift ;;
    --render-only) RENDER_ONLY=1; shift ;;
    --stop) STOP_ONLY=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "error: unknown argument '$1'" >&2; usage >&2; exit 2 ;;
  esac
done

PREPARE_ARGS=(
  --bind-host "$BIND_HOST"
  --https-port "$HTTPS_PORT"
  --http-port "$HTTP_PORT"
  --edge-subnet "$EDGE_SUBNET"
  --output-dir "$ROOT_DIR/.mendicant-https"
)
[[ -z "$DOMAIN" ]] || PREPARE_ARGS+=(--domain "$DOMAIN")
[[ -z "$TLS_MODE" ]] || PREPARE_ARGS+=(--mode "$TLS_MODE")

if [[ "$RENDER_ONLY" -eq 1 ]]; then
  python3 scripts/prepare_https.py "${PREPARE_ARGS[@]}"
  exit 0
fi

command -v docker >/dev/null 2>&1 || { echo "error: docker CLI is required" >&2; exit 1; }
docker info >/dev/null 2>&1 || { echo "error: Docker daemon is not reachable" >&2; exit 1; }
docker compose version >/dev/null 2>&1 || { echo "error: Docker Compose v2 is required" >&2; exit 1; }

docker compose version --short | python3 -c '
import re, sys
raw = sys.stdin.read().strip().lstrip("v")
m = re.match(r"(\d+)\.(\d+)\.(\d+)", raw)
if not m or tuple(map(int, m.groups())) < (2, 24, 4):
    raise SystemExit("error: HTTPS mode needs Docker Compose >= 2.24.4 for !reset port removal")
'

PROJECT_NAME="$(python3 - "$PROJECT_OVERRIDE" <<'PY'
from pathlib import Path
import os, re, sys

override = sys.argv[1]
shell_project = os.environ.get("COMPOSE_PROJECT_NAME", "")
file_project = ""
p = Path(".env")
if p.is_file():
    for line in p.read_text().splitlines():
        if line.startswith("COMPOSE_PROJECT_NAME="):
            file_project = line.split("=", 1)[1].strip().strip("\"'")
value = override or shell_project or file_project or "mendicant"
if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", value):
    raise SystemExit("error: invalid Compose project name (use lowercase letters, digits, _ or -)")
print(value)
PY
)"

if [[ "$STOP_ONLY" -eq 1 ]]; then
  INSTALLED_FILE="$ROOT_DIR/.mendicant-https/installed.json"
  [[ -f "$INSTALLED_FILE" && -f "$ROOT_DIR/.mendicant-https/https.env" ]] || {
    echo "error: this checkout has no recorded HTTPS deployment; refusing to stop a Compose project" >&2
    exit 1
  }
  SAVED_PROJECT="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["project_name"])' "$INSTALLED_FILE")"
  set -a
  . "$ROOT_DIR/.mendicant-https/https.env"
  set +a
  docker compose --project-name "$SAVED_PROJECT" --env-file "$ROOT_DIR/.env" \
    -f "$ROOT_DIR/docker-compose.yml" -f "$ROOT_DIR/docker-compose.https.yml" down --remove-orphans
  rm -f "$INSTALLED_FILE"
  echo "HTTPS services for project '$SAVED_PROJECT' stopped. Named volumes and CA files were preserved."
  exit 0
fi

# Create base secrets if absent. HTTPS env values live separately in .mendicant-https/https.env.
python3 - <<'PY'
import os
from pathlib import Path
import secrets
import stat

p = Path(".env")
if not p.exists():
    sock_gid = ""
    sock = Path("/var/run/docker.sock")
    if sock.exists():
        sock_gid = str(sock.stat().st_gid)
    content = "\n".join([
        "MENDICANT_TAG=0.2.0a1",
        "MENDICANT_PORT=8787",
        "MENDICANT_BIND_HOST=127.0.0.1",
        "MENDICANT_SANDBOX_IMAGE=mendicant/sandbox:0.2.0a1",
        f"MENDICANT_SECRET_KEY={secrets.token_urlsafe(36)}",
        f"MENDICANT_INTERNAL_TOKEN={secrets.token_urlsafe(32)}",
        f"MENDICANT_SANDBOX_TOKEN={secrets.token_urlsafe(32)}",
        f"DOCKER_GID={sock_gid or '0'}",
        "MENDICANT_CONTROL_NET_CIDRS=",
        "MENDICANT_PROXY_SSL_INSECURE=0",
        "",
    ])
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(content)
else:
    p.chmod(stat.S_IRUSR | stat.S_IWUSR)
PY

SUMMARY_JSON="$(python3 scripts/prepare_https.py "${PREPARE_ARGS[@]}")"
printf '%s\n' "$SUMMARY_JSON" > .mendicant-https/summary.json
python3 - "$PROJECT_NAME" <<'PY'
import json, sys
from pathlib import Path
p = Path(".mendicant-https/summary.json")
d = json.loads(p.read_text())
d["project_name"] = sys.argv[1]
p.write_text(json.dumps(d, indent=2) + "\n")
PY

set -a
# Values are generated by our own renderer with shell quoting and contain no secrets.
. "$ROOT_DIR/.mendicant-https/https.env"
set +a

COMPOSE=(
  docker compose --project-name "$PROJECT_NAME" --env-file "$ROOT_DIR/.env"
  -f "$ROOT_DIR/docker-compose.yml" -f "$ROOT_DIR/docker-compose.https.yml"
)

CADDY_IMAGE="caddy:2.10.2@sha256:c3d7ee5d2b11f9dc54f947f68a734c84e9c9666c92c88a7f30b9cba5da182adb"

# Verify merge rules and expose no secrets from config output.
"${COMPOSE[@]}" config --quiet
"${COMPOSE[@]}" config --format json | python3 -c '
import json, sys
cfg = json.load(sys.stdin)
app = cfg["services"]["app"]
assert not app.get("ports"), "app must not publish host ports in HTTPS mode"
caddy = cfg["services"]["caddy"]
assert len(caddy.get("ports", [])) == 2, caddy.get("ports")
import os
hp = int(os.environ["MENDICANT_HTTPS_PORT"])
http_p = int(os.environ["MENDICANT_HTTP_PORT"])
assert {int(p["target"]) for p in caddy["ports"]} == {hp, 80}, caddy["ports"]
assert {int(p["published"]) for p in caddy["ports"]} == {hp, http_p}, caddy["ports"]
assert app["environment"]["MENDICANT_SECURE_COOKIES"] in ("true", True)
print("Compose HTTPS topology verified: app host ports = 0, Caddy ports = 2")
'


MENDICANT_HTTPS_EDGE_SUBNET="$MENDICANT_HTTPS_EDGE_SUBNET" PROJECT_NAME="$PROJECT_NAME" python3 - <<'PY'
import ipaddress, json, os, subprocess

desired = ipaddress.IPv4Network(os.environ["MENDICANT_HTTPS_EDGE_SUBNET"])
project = os.environ["PROJECT_NAME"]
ids = subprocess.check_output(["docker", "network", "ls", "-q"], text=True).split()
networks = json.loads(subprocess.check_output(["docker", "network", "inspect", *ids], text=True)) if ids else []
for net in networks:
    labels = net.get("Labels") or {}
    own = labels.get("com.docker.compose.project") == project and labels.get("com.docker.compose.network") == "https-edge"
    for cfg in (net.get("IPAM", {}).get("Config") or []):
        raw = cfg.get("Subnet", "")
        try:
            candidate = ipaddress.IPv4Network(raw, strict=False)
        except ValueError:
            continue
        if own:
            if candidate != desired:
                raise SystemExit(f"error: existing HTTPS edge network uses {candidate}; run --stop or keep --edge-subnet {candidate}")
        elif candidate.overlaps(desired):
            raise SystemExit(f"error: edge subnet {desired} overlaps Docker network {net.get('Name')} ({candidate}); pass --edge-subnet with an unused range")
PY

"${COMPOSE[@]}" pull caddy
docker run --rm --entrypoint /usr/bin/caddy \
  -v "$MENDICANT_CADDYFILE_PATH:/etc/caddy/Caddyfile:ro" \
  "$CADDY_IMAGE" validate --config /etc/caddy/Caddyfile --adapter caddyfile

if [[ "$SKIP_BUILD" -eq 0 ]]; then
  SANDBOX_IMAGE="$(python3 - <<'PY'
from pathlib import Path
image = "mendicant/sandbox:0.2.0a1"
for line in Path(".env").read_text().splitlines():
    if line.startswith("MENDICANT_SANDBOX_IMAGE="):
        image = line.split("=", 1)[1]
print(image)
PY
)"
  docker build -f docker/Dockerfile.sandbox -t "$SANDBOX_IMAGE" .
  "${COMPOSE[@]}" build app proxy sandbox-manager
fi

# Mark that this script is about to manage the HTTPS deployment, allowing safe cleanup if health checks fail.
python3 - "$PROJECT_NAME" <<'PY'
import json, sys
from pathlib import Path
Path(".mendicant-https/installed.json").write_text(json.dumps({"project_name": sys.argv[1]}, indent=2) + "\n")
PY

"${COMPOSE[@]}" up -d

URL_HOST="$(python3 -c 'from urllib.parse import urlsplit; import sys; u=urlsplit(sys.argv[1]); print(u.hostname)' "$MENDICANT_PUBLIC_ORIGIN")"
CONNECT_IP="127.0.0.1"
if [[ "$MENDICANT_HTTPS_BIND_HOST" != "0.0.0.0" && "$MENDICANT_HTTPS_BIND_HOST" != "127.0.0.1" ]]; then
  CONNECT_IP="$MENDICANT_HTTPS_BIND_HOST"
fi
RESOLVE_SPEC="${URL_HOST}:${MENDICANT_HTTPS_PORT}:${CONNECT_IP}"

DEADLINE=$(( $(date +%s) + 180 ))
READY=0
while [[ $(date +%s) -lt "$DEADLINE" ]]; do
  if curl -ksSf --max-time 5 --resolve "$RESOLVE_SPEC" "$MENDICANT_PUBLIC_ORIGIN/api/ready" >/dev/null 2>&1; then
    READY=1
    break
  fi
  sleep 2
done
if [[ "$READY" -ne 1 ]]; then
  echo "error: HTTPS endpoint did not become ready. Recent Caddy logs:" >&2
  "${COMPOSE[@]}" logs --tail=60 caddy >&2
  exit 1
fi

CA_FILE=""
TLS_MODE_USED="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["mode"])' "$ROOT_DIR/.mendicant-https/summary.json")"

if [[ "$TLS_MODE_USED" == "internal" ]]; then
  CA_FILE="$ROOT_DIR/.mendicant-https/mendicant-local-root-ca.crt"
  "${COMPOSE[@]}" cp caddy:/data/caddy/pki/authorities/local/root.crt "$CA_FILE"
  chmod 0644 "$CA_FILE"
  curl --cacert "$CA_FILE" -fsS --max-time 15 --resolve "$RESOLVE_SPEC" "$MENDICANT_PUBLIC_ORIGIN/api/ready" >/dev/null
else
  # Verify a publicly trusted certificate, not just encrypted transport with -k.
  curl -fsS --max-time 20 --resolve "$RESOLVE_SPEC" "$MENDICANT_PUBLIC_ORIGIN/api/ready" >/dev/null
fi

REDIRECT="$(curl -s -o /dev/null --max-time 10 --resolve "${URL_HOST}:${MENDICANT_HTTP_PORT}:${CONNECT_IP}" \
  -w '%{http_code} %{redirect_url}' "http://${URL_HOST}:${MENDICANT_HTTP_PORT}/api/ready")"
case "$REDIRECT" in
  301\ https://*|308\ https://*) ;;
  *) echo "error: expected HTTP-to-HTTPS redirect, got: $REDIRECT" >&2; exit 1 ;;
esac

python3 - "$MENDICANT_PUBLIC_ORIGIN" "$TLS_MODE_USED" "$CA_FILE" <<'PY'
import json, sys
from pathlib import Path
Path(".mendicant-https/connection-info.json").write_text(json.dumps({
    "url": sys.argv[1], "tls_mode": sys.argv[2], "ca_certificate": sys.argv[3] or None,
}, indent=2) + "\n")
PY

echo
echo "Mendicant HTTPS is running: $MENDICANT_PUBLIC_ORIGIN"
echo "Verified: app has no host-published plain HTTP port, HTTP redirects to HTTPS, and HTTPS health responds."
if [[ -n "$CA_FILE" ]]; then
  echo "Local CA root certificate (public file only): $CA_FILE"
  echo "Import that root CA on each client device before browsing; never copy Caddy's private key."
fi
if [[ "$TLS_MODE_USED" == "public" ]]; then
  echo "Public ACME certificate validated by local CA store."
fi
