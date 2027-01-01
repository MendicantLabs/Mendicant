#!/bin/sh
# Local CI runner (PRD 15.2). Two explicit tiers:
#
#   ./scripts/ci_local.sh                fast tier (L1-L3 + M1 headless E2E, no Docker)
#   ./scripts/ci_local.sh --with-docker  fast tier + L4 real-Docker M2 exit gates
#   ./scripts/ci_local.sh --full         PRD v1 release tier (L4 Docker + L5 headless + L6 Playwright + Lighthouse a11y)
#
# Rule: if a required check is skipped or unavailable in its tier, exit non-zero
# rather than reporting green. Fast tier prints what it deliberately did NOT run.
set -eu

cd "$(dirname "$0")/.."

TIER="fast"
case "${1:-}" in
  "") ;;
  --full) TIER="full" ;;
  --with-docker) TIER="with-docker" ;;
  --help|-h)
    echo "Usage: $0 [--with-docker|--full]"
    echo "  default:       fast tier (schema/Alembic parity, ruff, pytest zero-skip, supply-chain, web lint/typecheck/test/build)"
    echo "  --with-docker: adds L4 real-Docker E2E (tests_l4/, zero skips enforced); the M2 exit gate tier"
    echo "  --full :       PRD v1 release tier: fast tier (incl. L5 A/B/C) + L4 Docker + L6 Playwright + Lighthouse a11y >=90"
    exit 0
    ;;
  *) echo "error: unknown argument '$1' (expected --with-docker or --full)" >&2; exit 2 ;;
esac

PYTHON_BIN="${MENDICANT_PYTHON:-python3}"

if [ "$TIER" = "with-docker" ] || [ "$TIER" = "full" ]; then
  if ! command -v docker >/dev/null 2>&1 || ! docker info >/dev/null 2>&1; then
    echo "error: $1 requested but Docker is unavailable; refusing to run or report green" >&2
    exit 1
  fi
  if ! docker compose version >/dev/null 2>&1; then
    echo "error: $1 requested but Docker Compose v2 is unavailable" >&2
    exit 1
  fi
fi

echo "== python and pyproject validation =="
"$PYTHON_BIN" - <<'PY'
import pathlib, sys, tomllib
if sys.version_info < (3, 12):
    raise SystemExit(f"Python >=3.12 required, running {sys.version.split()[0]}")
data = tomllib.loads(pathlib.Path("pyproject.toml").read_text(encoding="utf-8"))
project = data["project"]
version_txt = pathlib.Path("mendicant/version.txt").read_text(encoding="utf-8").strip()
assert project["version"] == version_txt, (project["version"], version_txt)
assert "textual" not in " ".join(project["dependencies"]).lower()
print(f"pyproject ok: mendicant {version_txt}, Python {sys.version.split()[0]}")
PY

echo "== supply-chain license gate =="
"$PYTHON_BIN" scripts/supply_chain_inventory.py \
  --allowlist docs/mendicant/supply-chain-allowlist.json > /dev/null

echo "== SQLite Alembic upgrade head + drift check + integrity (from foreign CWD) =="
M0_TMP="$(mktemp -d -t mendicant-ci.XXXXXX)"
REPO_ROOT="$(pwd -P)"
trap 'rm -rf "$M0_TMP"' EXIT INT TERM
(
  cd "$M0_TMP"
  PYTHONPATH="$REPO_ROOT" MENDICANT_DB="$M0_TMP/ci.db" "$PYTHON_BIN" - <<'PY'
import os, sqlite3
from mendicant.db.migrate import upgrade_database, check_database_drift

db_path = os.path.abspath(os.environ["MENDICANT_DB"])
upgrade_database(db_path)
check_database_drift(f"sqlite+aiosqlite:///{db_path}")
con = sqlite3.connect(db_path)
try:
    integrity = con.execute("PRAGMA integrity_check").fetchone()[0]
    fk_rows = con.execute("PRAGMA foreign_key_check").fetchall()
    all_names = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
finally:
    con.close()
fts_suffixes = ("_data", "_idx", "_docsize", "_config", "_content")
base_tables = [n for n in all_names if n != 'alembic_version' and not n.endswith("_fts") and not n.endswith(fts_suffixes)]
assert integrity == "ok", integrity
assert not fk_rows, fk_rows
print(f"migrations + alembic check ok ({len(base_tables)} base tables, integrity=ok)")
PY
  MENDICANT_DB="$M0_TMP/cli.db" "$PYTHON_BIN" -m alembic -c "$REPO_ROOT/alembic.ini" upgrade head
  MENDICANT_DB="$M0_TMP/cli.db" "$PYTHON_BIN" -m alembic -c "$REPO_ROOT/alembic.ini" check
)

echo "== OpenAPI schema snapshot =="
PYTHONPATH="$PWD" "$PYTHON_BIN" scripts/export_openapi.py --check

echo "== ruff static lint =="
"$PYTHON_BIN" -m ruff check mendicant scripts tests

echo "== full test suite (zero skips) =="
JUNIT="$M0_TMP/junit.xml"
"$PYTHON_BIN" -m pytest tests/ -q -ra --junitxml="$JUNIT"

echo "== skipped is not passed =="
"$PYTHON_BIN" - "$JUNIT" <<'PY'
import sys
import xml.etree.ElementTree as ET

tree = ET.parse(sys.argv[1])
skipped = [
    f"{tc.get('classname')}::{tc.get('name')}: "
    + (tc.findtext("skipped") or "no reason")
    for ts in tree.iter("testsuite")
    for tc in ts.iter("testcase")
    if tc.find("skipped") is not None
]
if skipped:
    print(f"{len(skipped)} test(s) skipped; skipped is not passed:")
    print("\n".join(skipped))
    sys.exit(1)
print("no skipped tests")
PY

echo "== frontend lint, typecheck, unit test, production build =="
if ! command -v npm >/dev/null 2>&1 || ! command -v node >/dev/null 2>&1; then
  echo "error: Node/npm required for fast tier frontend checks" >&2
  exit 1
fi
(
  cd web
  npm ci
  npm run lint
  npm run typecheck
  npm test
  npm run build
  npm audit --omit=dev --audit-level=high
)

if [ "$TIER" = "with-docker" ] || [ "$TIER" = "full" ]; then
  echo "== M2 L4 Docker containment E2E =="
  if ! command -v docker >/dev/null 2>&1 || ! docker info >/dev/null 2>&1; then
    echo "error: Docker tier requested but Docker is unavailable; refusing to report green" >&2
    exit 1
  fi
  if ! docker compose version >/dev/null 2>&1; then
    echo "error: Docker Compose v2 is required for L4 tests" >&2
    exit 1
  fi
  L4_JUNIT="$M0_TMP/l4-junit.xml"
  PYTHONPATH="$PWD" "$PYTHON_BIN" -m pytest tests_l4/ -q --junitxml="$L4_JUNIT"
  "$PYTHON_BIN" - "$L4_JUNIT" <<'PY'
import sys
import xml.etree.ElementTree as ET

tree = ET.parse(sys.argv[1])
cases = list(tree.iter("testcase"))
skipped = [tc.get("name") for tc in cases if tc.find("skipped") is not None]
if not cases:
    print("L4 suite collected zero tests; refusing to report pass")
    sys.exit(1)
if skipped:
    print("L4 skipped tests (not allowed):", skipped)
    sys.exit(1)
print(f"L4 zero-skip verified ({len(cases)} testcases)")
PY
  if [ "$TIER" = "with-docker" ]; then
    echo "ci_local Docker tier (fast tier incl. L5 A/B/C + L4 containment): ALL GATES PASSED"
    echo "Note: PRD v1 release gate (L6 Playwright + Lighthouse a11y in addition to L4) runs via: ./scripts/ci_local.sh --full"
    exit 0
  fi

  echo "== M3 L6 Playwright E2E (Chromium full + Firefox/WebKit smoke, zero skips/retries) =="
  export L6_WORK_DIR="${L6_WORK_DIR:-$M0_TMP/l6-work}"
  export L6_PORT="${L6_PORT:-$((19500 + ($$ % 1000)))}"
  export MENDICANT_L6_PYTHON="$PYTHON_BIN"
  (
    cd web
    L6_JSON="$L6_WORK_DIR/playwright-results.json"
    npx playwright test
    "$PYTHON_BIN" - "$L6_JSON" <<'PY'
import json, sys
with open(sys.argv[1], encoding="utf-8") as fh:
    data = json.load(fh)
stats = data.get("stats", {})
total_expected = int(stats.get("expected", 0))
unexpected = int(stats.get("unexpected", 0))
skipped = int(stats.get("skipped", 0))
flaky = int(stats.get("flaky", 0))
print(f"L6 Playwright stats: passed={total_expected} failed={unexpected} skipped={skipped} flaky={flaky}")
if total_expected <= 0 or unexpected or skipped or flaky:
    raise SystemExit("L6 gate requires >0 passing tests and zero failed/skipped/flaky tests")
PY
  )

  echo "== M3 Lighthouse accessibility gate (>=90 on main pages) =="
  LH_OUT_JSON="$M0_TMP/lighthouse-a11y.json" MENDICANT_L6_PYTHON="$PYTHON_BIN" node web/scripts/lighthouse-a11y.mjs
  echo "ci_local --full v1 release tier (L1-L6 + Lighthouse accessibility): ALL GATES PASSED"
  exit 0
fi

echo "ci_local fast tier: ALL GATES PASSED"
echo "Fast tier covers L1-L3, L5 Scenario A/B/C headless E2E and SIGKILL crash recovery inside pytest tests/, plus frontend lint/typecheck/vitest/build/audit."
echo "Docker tier (L4 containment) runs via: ./scripts/ci_local.sh --with-docker"
echo "PRD v1 release tier (L4 + L6 Playwright + Lighthouse accessibility >=90) runs via: ./scripts/ci_local.sh --full on a Docker host with Playwright browsers installed."
echo "Fast tier deliberately did NOT run: L4 real-Docker suite, L6 browser suite, and Lighthouse."
