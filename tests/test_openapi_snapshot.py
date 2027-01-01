"""OpenAPI contract snapshot regression test (PRD 15.2)."""

from __future__ import annotations

import json
from pathlib import Path

from mendicant.api.app import create_app

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_committed_openapi_snapshot_matches_app() -> None:
    snapshot_path = REPO_ROOT / "openapi.json"
    assert snapshot_path.is_file(), "openapi.json must be committed"
    expected = json.loads(snapshot_path.read_text(encoding="utf-8"))
    app = create_app("sqlite+aiosqlite:///:memory:", fixture=True)
    assert app.openapi() == expected
    assert "/api/health" in expected["paths"]
    assert "/api/ready" in expected["paths"]
