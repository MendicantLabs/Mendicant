#!/usr/bin/env bash
# Online backup of Mendicant SQLite DB + evidence blobs into a verified zip.
#
# Default (Compose) mode runs the online SQLite .backup() helper inside the app
# container (no root needed on host) and copies the zip to ./backups on the host.
# Local mode (--local --db PATH) runs directly on host paths.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT_DIR"

OUT_DIR="./backups"
MODE="compose"
DB_PATH=""
ARTIFACTS_DIR=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --out-dir) OUT_DIR="${2:-}"; [[ -n "$OUT_DIR" ]] || { echo "error: --out-dir needs value" >&2; exit 2; }; shift 2 ;;
    --local) MODE="local"; shift ;;
    --db) DB_PATH="${2:-}"; shift 2 ;;
    --artifacts-dir) ARTIFACTS_DIR="${2:-}"; shift 2 ;;
    -h|--help)
      echo "Usage: $0 [--out-dir DIR] | [--local --db PATH [--artifacts-dir DIR] [--out-dir DIR]]"
      exit 0
      ;;
    *) echo "error: unknown argument '$1'" >&2; exit 2 ;;
  esac
done

if [[ "$MODE" == "local" ]]; then
  [[ -n "$DB_PATH" ]] || { echo "error: --local requires --db PATH" >&2; exit 2; }
  python3 "$ROOT_DIR/scripts/offline_backup_restore.py" backup \
    --db "$DB_PATH" --out-dir "$OUT_DIR" \
    ${ARTIFACTS_DIR:+--artifacts-dir "$ARTIFACTS_DIR"}
  exit 0
fi

command -v docker >/dev/null 2>&1 || { echo "error: docker is required" >&2; exit 1; }
mkdir -p "$OUT_DIR"

RESULT_JSON="$(docker compose exec -T app python /opt/scripts/offline_backup_restore.py backup \
  --db /data/mendicant.db --out-dir /data/backups)"

FILENAME="$(printf '%s' "$RESULT_JSON" | python3 -c 'import json,sys; print(json.load(sys.stdin)["filename"])')"
EXPECTED_SHA="$(printf '%s' "$RESULT_JSON" | python3 -c 'import json,sys; print(json.load(sys.stdin)["sha256"])')"

docker compose cp "app:/data/backups/${FILENAME}" "${OUT_DIR}/${FILENAME}"
ACTUAL_SHA="$(python3 - "$OUT_DIR/$FILENAME" <<'PY'
import hashlib, sys
h = hashlib.sha256()
with open(sys.argv[1], 'rb') as f:
    for chunk in iter(lambda: f.read(1 << 20), b''):
        h.update(chunk)
print(h.hexdigest())
PY
)"

if [[ "$ACTUAL_SHA" != "$EXPECTED_SHA" ]]; then
  echo "error: copied backup SHA-256 mismatch" >&2
  exit 1
fi

python3 - "$OUT_DIR/$FILENAME" "$EXPECTED_SHA" <<'PY'
import json, sys
print(json.dumps({"backup_path": sys.argv[1], "sha256": sys.argv[2]}, indent=2))
PY
