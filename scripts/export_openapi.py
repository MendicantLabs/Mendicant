#!/usr/bin/env python3
"""Export or verify the committed FastAPI OpenAPI snapshot (PRD 15.2)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SNAPSHOT_PATH = REPO_ROOT / "openapi.json"


def build_openapi() -> dict:
    from mendicant.api.app import create_app

    app = create_app("sqlite+aiosqlite:///:memory:", fixture=True)
    return app.openapi()


def render(data: dict) -> str:
    return json.dumps(data, indent=2, sort_keys=True) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="fail if openapi.json differs from live app schema")
    parser.add_argument("--output", type=Path, default=SNAPSHOT_PATH)
    args = parser.parse_args()
    text = render(build_openapi())
    if args.check:
        if not args.output.is_file():
            print(f"error: missing OpenAPI snapshot {args.output}", file=sys.stderr)
            return 1
        if args.output.read_text(encoding="utf-8") != text:
            print(f"error: {args.output} is stale; run scripts/export_openapi.py and commit the result", file=sys.stderr)
            return 1
        print(f"OpenAPI snapshot ok: {args.output.name}")
        return 0
    args.output.write_text(text, encoding="utf-8")
    print(f"wrote {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
