#!/usr/bin/env bash
# Offline verified restore from a Mendicant backup zip (M2).
#
# Stops the app container (releases the SQLite flock), verifies and restores
# inside a one-shot container on the mendicant-data volume (offline restore
# writes its own pre-restore backup into /data/backups first), then restarts app
# (which runs Alembic upgrade to head on startup) and waits for /api/ready.
#
# Requires explicit --yes confirmation. Use --local --db PATH for host-only files.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT_DIR"

ARCHIVE=""
CONFIRM=0
MODE="compose"
DB_PATH=""
ARTIFACTS_DIR=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --archive) ARCHIVE="${2:-}"; [[ -n "$ARCHIVE" ]] || { echo "error: --archive needs value" >&2; exit 2; }; shift 2 ;;
    --yes) CONFIRM=1; shift ;;
    --local) MODE="local"; shift ;;
    --db) DB_PATH="${2:-}"; shift 2 ;;
    --artifacts-dir) ARTIFACTS_DIR="${2:-}"; shift 2 ;;
    -h|--help)
      echo "Usage: $0 --archive FILE.zip --yes | --local --archive FILE.zip --db PATH --yes"
      exit 0
      ;;
    *) echo "error: unknown argument '$1'" >&2; exit 2 ;;
  esac
done

[[ -n "$ARCHIVE" ]] || { echo "error: --archive FILE.zip is required" >&2; exit 2; }
[[ -f "$ARCHIVE" ]] || { echo "error: archive not found: $ARCHIVE" >&2; exit 1; }
if [[ "$CONFIRM" -ne 1 ]]; then
  echo "error: restore overwrites the live database; re-run with --yes to confirm" >&2
  exit 2
fi

if [[ "$MODE" == "local" ]]; then
  [[ -n "$DB_PATH" ]] || { echo "error: --local requires --db PATH" >&2; exit 2; }
  python3 "$ROOT_DIR/scripts/offline_backup_restore.py" restore \
    --db "$DB_PATH" --archive "$(cd "$(dirname "$ARCHIVE")" && pwd)/$(basename "$ARCHIVE")" \
    ${ARTIFACTS_DIR:+--artifacts-dir "$ARTIFACTS_DIR"}
  exit 0
fi

command -v docker >/dev/null 2>&1 || { echo "error: docker is required" >&2; exit 1; }

ARCH_BASE="$(basename "$ARCHIVE")"
PORT="${MENDICANT_PORT:-}"
if [[ -z "$PORT" && -f .env ]]; then
  PORT_ENV="$(grep -E '^MENDICANT_PORT=' .env | tail -1 | cut -d= -f2- || true)"
  PORT="${PORT_ENV:-}"
fi
PORT="${PORT:-8787}"

# Stage a copy in a fresh 0755 dir with a 0644 archive file. Operator archive dirs
# (and mkdtemp work dirs) are often mode 0700 owned by the host user, which UID
# 10001 inside the one-shot container cannot traverse (EACCES on bind mount).
STAGE_DIR="$(mktemp -d "${TMPDIR:-/tmp}/mendicant-restore-stage.XXXXXX")"
chmod 0755 "$STAGE_DIR"
cp "$ARCHIVE" "$STAGE_DIR/$ARCH_BASE"
chmod 0644 "$STAGE_DIR/$ARCH_BASE"

echo "== Stopping app container to release SQLite lock =="
docker compose stop app

STARTED=0
cleanup_restart() {
  rm -rf "$STAGE_DIR" 2>/dev/null || true
  if [[ "$STARTED" -eq 0 ]]; then
    docker compose up -d app >/dev/null 2>&1 || true
    END=$(( $(date +%s) + 120 ))
    while [[ $(date +%s) -lt "$END" ]]; do
      CODE="$(curl -s -o /dev/null -w '%{http_code}' --max-time 3 "http://127.0.0.1:${PORT}/api/ready" || true)"
      [[ "$CODE" == "200" ]] && break
      sleep 2
    done
  fi
}
trap cleanup_restart EXIT

echo "== Restoring and verifying archive in one-shot container =="
docker compose run --rm -T \
  -v "${STAGE_DIR}:/mnt/mendicant-restore:ro" \
  --entrypoint python \
  app /opt/scripts/offline_backup_restore.py restore \
  --db /data/mendicant.db \
  --archive "/mnt/mendicant-restore/${ARCH_BASE}" \
  --artifacts-dir /data/artifacts

echo "== Restarting app (Alembic upgrade runs on startup) =="
docker compose up -d app
STARTED=1

DEADLINE=$(( $(date +%s) + 180 ))
while [[ $(date +%s) -lt "$DEADLINE" ]]; do
  CODE="$(curl -s -o /dev/null -w '%{http_code}' --max-time 4 "http://127.0.0.1:${PORT}/api/ready" || true)"
  if [[ "$CODE" == "200" ]]; then
    echo "Restore complete and /api/ready is healthy at http://127.0.0.1:${PORT}"
    exit 0
  fi
  sleep 2
done

echo "error: app did not become ready within 180s after restore" >&2
exit 1
