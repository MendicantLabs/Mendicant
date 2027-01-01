"""M4 supply-chain, SBOM, pip-audit gate, clean-room and workflow static tests."""

from __future__ import annotations

import datetime as dt
from pathlib import Path

import pytest
import yaml

from scripts import pip_audit_gate
from scripts.cleanroom_audit import main as cleanroom_main
from scripts.generate_third_party_notices import build_markdown as notices_md
from scripts.release.sbom import python_runtime_closure, web_production_components

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_sbom_lock_pins_and_prod_web_scope():
    py = python_runtime_closure()
    assert len(py) == 63
    for name, comp in py.items():
        assert comp["purl"].startswith("pkg:pypi/")
        assert comp["licenses"][0]["license"]["name"]
        assert not comp["purl"].endswith("@None")
    # Dev-only packages must not appear in runtime SBOM.
    assert "pytest" not in py and "ruff" not in py and "build" not in py
    assert "mitmproxy" not in py

    web = web_production_components()
    assert len(web) == 140
    web_names = {c["name"] for c in web}
    assert "@xyflow/react" in web_names
    assert "lighthouse" not in web_names
    assert "eslint" not in web_names


def test_third_party_notices_generator_is_current():
    current = (REPO_ROOT / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
    assert notices_md() == current
    assert "svglib" in current and "LGPL-3.0-or-later" in current


def test_pip_audit_gate_exceptions_and_expiry():
    ignore = [
        {
            "id": "CVE-TEST-1",
            "package": "demo",
            "reason": "unreachable code path reviewed",
            "review_by": (dt.date.today() + dt.timedelta(days=30)).isoformat(),
        }
    ]
    clean = {"dependencies": [{"name": "demo", "version": "1.0", "vulns": [{"id": "CVE-TEST-1", "aliases": []}]}]}
    assert pip_audit_gate.evaluate_report(clean, ignore)["pass"] is True

    unexpected = {"dependencies": [{"name": "other", "version": "2.0", "vulns": [{"id": "CVE-NEW-9", "aliases": []}]}]}
    res = pip_audit_gate.evaluate_report(unexpected, ignore)
    assert res["pass"] is False and len(res["unmatched_vulnerabilities"]) == 1

    # Stale unused exception must fail (prevents stale allowlists).
    stale = pip_audit_gate.evaluate_report({"dependencies": []}, ignore)
    assert stale["pass"] is False and stale["unused_exceptions"] == ["CVE-TEST-1"]

    expired = [dict(ignore[0], review_by="2020-01-01")]
    with pytest.raises(SystemExit):
        pip_audit_gate.evaluate_report({"dependencies": []}, expired)


def test_cleanroom_audit_passes():
    assert cleanroom_main([]) == 0


def test_github_workflows_static_gates_present():
    ci_text = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    e2e_text = (REPO_ROOT / ".github" / "workflows" / "e2e.yml").read_text(encoding="utf-8")
    rel_text = (REPO_ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    for t in (ci_text, e2e_text, rel_text):
        yaml.safe_load(t)
        assert "actions/checkout@v4" not in t  # Node 20 action deprecated/removed on runners
    assert "mitmproxy>=12,<13" in ci_text
    assert "gitleaks/gitleaks-action@v3" in ci_text
    assert "pip_audit_gate.py" in ci_text
    assert "ci_local.sh --full" in e2e_text
    assert "docker/build-push-action@v7" in rel_text and "sigstore/cosign-installer@v4.1.4" in rel_text
    assert "inputs.push" in rel_text


def test_notices_and_sbom_ignore_local_venv_metadata(monkeypatch, tmp_path):
    """Simulate local venv upgraded packages: notices/SBOM must stay byte-identical."""
    import importlib.metadata as real_im
    from scripts.release import sbom

    def _boom(*args, **kwargs):
        raise AssertionError("python_runtime_closure must not read local installed metadata")

    monkeypatch.setattr(real_im, "distribution", _boom)
    # Even if LICENSE_MAP_PATH is patched to a wrong-version map copy, guard rejects it.
    closure1 = sbom.python_runtime_closure()
    assert notices_md() == (REPO_ROOT / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")

    bad_map = dict(__import__("json").loads(sbom.LICENSE_MAP_PATH.read_text(encoding="utf-8")))
    first = next(iter(bad_map))
    bad_map[first] = dict(bad_map[first], version="0.0.0-wrong")
    bad_file = tmp_path / "bad_map.json"
    import json as _json

    bad_file.write_text(_json.dumps(bad_map), encoding="utf-8")
    monkeypatch.setattr(sbom, "LICENSE_MAP_PATH", bad_file)
    with pytest.raises(ValueError):
        sbom.python_runtime_closure()
    assert closure1
