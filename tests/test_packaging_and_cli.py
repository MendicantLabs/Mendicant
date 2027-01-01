"""Regression tests for packaging data, version lookup, and CLI parsing (M0)."""

from __future__ import annotations

import importlib.util
import json
import tomllib
from pathlib import Path

import pytest

import mendicant
from mendicant.__main__ import _split_admin_argv, main

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def isolated_fixture_db(monkeypatch, tmp_path):
    db_file = tmp_path / "fixture.db"
    monkeypatch.setenv("MENDICANT_FIXTURE_DB", str(db_file))
    yield db_file


def test_package_data_and_version_shipped_in_package():
    root = Path(mendicant.__file__).resolve().parent
    assert (root / "version.txt").read_text(encoding="utf-8").strip() == "0.2.0a1"
    assert mendicant.__version__ == "0.2.0a1"
    assert (root / "alembic.ini").is_file()
    assert (root / "alembic" / "env.py").is_file()
    assert (root / "db" / "graph.py").is_file()
    assert (root / "db" / "migrate.py").is_file()
    assert (root / "api" / "app.py").is_file()


def test_admin_argv_split_handles_flags_before_and_after_admin():
    assert _split_admin_argv(["admin", "status", "--fixture", "--json"]) == (
        [],
        ["status", "--fixture", "--json"],
    )
    assert _split_admin_argv(["--fixture", "admin", "status", "--json"]) == (
        ["--fixture"],
        ["status", "--json"],
    )
    assert _split_admin_argv(["--db", "x.db", "admin", "status"]) == (
        ["--db", "x.db"],
        ["status"],
    )
    # Global option values equal to 'admin' are never mistaken for the subcommand.
    assert _split_admin_argv(["--db", "admin"]) == (["--db", "admin"], None)


def test_cli_help_and_version(capsys):
    with pytest.raises(SystemExit) as exc_admin_help:
        main(["admin", "--help"])
    assert exc_admin_help.value.code == 0
    out = capsys.readouterr().out
    assert "usage: mendicant admin" in out
    assert "setup-fixture" in out

    with pytest.raises(SystemExit) as exc_ver:
        main(["--version"])
    assert exc_ver.value.code == 0
    assert capsys.readouterr().out.strip() == "mendicant 0.2.0a1"

    with pytest.raises(SystemExit) as exc_top_help:
        main(["--help"])
    assert exc_top_help.value.code == 0
    top = capsys.readouterr().out
    assert "serve" in top and "admin" in top
    assert "defaults to 'serve'" in top


def test_cli_serve_help_and_legacy_rejected(capsys):
    with pytest.raises(SystemExit) as exc_serve_help:
        main(["serve", "--help"])
    assert exc_serve_help.value.code == 0
    serve_help = capsys.readouterr().out
    for flag in ("--host", "--port", "--db", "--fixture", "--allow-remote-bind", "--log-level"):
        assert flag in serve_help
    assert "127.0.0.1" in serve_help and "8787" in serve_help

    with pytest.raises(SystemExit) as exc_legacy:
        main(["--legacy"])
    assert exc_legacy.value.code == 2

    with pytest.raises(SystemExit) as exc_serve_legacy:
        main(["serve", "--legacy"])
    assert exc_serve_legacy.value.code == 2


def test_default_command_dispatches_to_serve(monkeypatch, tmp_path):
    import mendicant.__main__ as cli

    seen = []

    def fake_run_serve(args):
        seen.append(args)
        return 0

    monkeypatch.setattr(cli, "_run_serve", fake_run_serve)
    monkeypatch.delenv("MENDICANT_HOST", raising=False)
    monkeypatch.delenv("MENDICANT_PORT", raising=False)

    with pytest.raises(SystemExit) as exc_default:
        cli.main([])
    assert exc_default.value.code == 0
    assert seen[-1].host == "127.0.0.1"
    assert seen[-1].port == 8787
    assert seen[-1].fixture is False

    with pytest.raises(SystemExit) as exc_fixture:
        cli.main(["--fixture", "--db", str(tmp_path / "d.db")])
    assert exc_fixture.value.code == 0
    assert seen[-1].fixture is True
    assert seen[-1].db == str(tmp_path / "d.db")


def test_cli_fixture_setup_and_status_json(isolated_fixture_db, tmp_path, capsys):
    with pytest.raises(SystemExit) as exc_setup:
        main(["admin", "setup-fixture", "--json"])
    assert exc_setup.value.code == 0
    setup_report = json.loads(capsys.readouterr().out)
    assert setup_report["ok"] is True

    with pytest.raises(SystemExit) as exc_status:
        main(["admin", "status", "--fixture", "--json"])
    assert exc_status.value.code == 0
    status = json.loads(capsys.readouterr().out)
    assert status["health"]["database"]["status"] == "ok"
    assert status["migrations_applied"] == ["0010_execution_readiness"]

    with pytest.raises(SystemExit) as exc_check:
        main(["--fixture", "admin", "check-migrations", "--json"])
    assert exc_check.value.code == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True

    # Global --db works both before and after 'admin'.
    custom_db = tmp_path / "custom.db"
    with pytest.raises(SystemExit) as exc_before:
        main(["--db", str(custom_db), "admin", "upgrade", "--json"])
    assert exc_before.value.code == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True
    assert custom_db.is_file()

    with pytest.raises(SystemExit) as exc_after:
        main(["admin", "check-migrations", "--db", str(custom_db), "--json"])
    assert exc_after.value.code == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True




def test_sqlite_only_rejects_postgres_dsn():
    from mendicant.db.base import normalize_database_url

    with pytest.raises(ValueError, match="SQLite-only"):
        normalize_database_url("postgresql+asyncpg://u:p@localhost/db")
    assert normalize_database_url("/tmp/example.db").startswith("sqlite+aiosqlite:///")


def test_live_config_manager_and_scope_validation():
    from mendicant.agents.config import ConfigManager
    from mendicant.agents.scope import EngagementScope

    cfg = {
        "version": 1,
        "profiles": [{
            "id": "local1", "name": "Local 1", "provider": "openai", "model": "m",
            "base_url": "http://127.0.0.1:9/v1", "api_key_env": "TEST_LLM_KEY",
        }],
        "usage_limits": {"max_calls_per_window": 50, "window_s": 3600, "max_cost_usd_per_window": 0},
        "scope": {
            "allowed_networks": ["10.50.0.0/24"],
            "allowed_domains": ["example.lab"],
            "denied_targets": ["10.50.0.5"],
        },
    }
    manager = ConfigManager()
    assert manager.validate(cfg) == []
    scope = EngagementScope(
        allowed_networks=cfg["scope"]["allowed_networks"],
        allowed_domains=cfg["scope"]["allowed_domains"],
        denied_targets=cfg["scope"]["denied_targets"],
    )
    assert scope.allows("10.50.0.9")
    assert not scope.allows("10.50.0.5")
    assert scope.allows("host.example.lab")

    invalid = {**cfg, "profiles": [{**cfg["profiles"][0], "model": ""}]}
    assert manager.validate(invalid), "blank profile model must be reported as a validation issue"


def test_no_legacy_namespace_and_branding_and_bundled_assets():
    import mendicant
    from mendicant.branding import PRODUCT_NAME, TAGLINE
    from mendicant.pets.catalog import COMPANIONS

    pkg_root = Path(mendicant.__file__).resolve().parent
    assert importlib.util.find_spec("mi" + "tsu") is None
    assert importlib.util.find_spec("mendicant.tui") is None
    assert importlib.util.find_spec("mendicant.config.storage") is None
    assert not (pkg_root / "tui").exists()
    assert not (pkg_root / "config" / "storage.py").exists()
    assert mendicant.__name__ == "mendicant"
    assert mendicant.__version__ == "0.2.0a1"

    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    project = pyproject["project"]
    assert project["version"] == "0.2.0a1"
    assert project["requires-python"] == ">=3.12"
    assert all("textual" not in dep.lower() for dep in project["dependencies"])
    assert "3.10" not in " ".join(project["classifiers"])
    assert "3.11" not in " ".join(project["classifiers"])

    assert pkg_root.name == "mendicant"
    for companion in COMPANIONS:
        assert companion.path.is_file(), f"missing companion sprite {companion.path}"
    assert (pkg_root / "assets" / "logo.svg").is_file()
    assert (pkg_root / "assets" / "icon.png").is_file()
    assert (pkg_root / "assets" / "cover.png").is_file()
    assert PRODUCT_NAME == "Mendicant"
    assert "red-team" in TAGLINE.lower()
    assert "Mendicant" in (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert COMPANIONS[0].id == "mendicant"
    assert COMPANIONS[0].name == "Mendicant"


def test_report_and_surface_map_render_with_bundled_assets(tmp_path):
    from mendicant.workspace.assessment_report import create_assessment_report
    from mendicant.workspace.surface_map import create_surface_map

    session_id = "a" * 32
    session = {
        "id": session_id,
        "title": "Rebrand asset smoke",
        "intel": {
            "assets": [{"type": "ip", "value": "10.10.10.5"}],
            "services": [],
            "findings": [],
            "observations": [],
            "exploits": [],
        },
    }
    map_result = create_surface_map(session, tmp_path)
    map_html = Path(map_result["path"]).read_text(encoding="utf-8")
    assert "Mendicant" in map_html
    assert ("mi" + "tsu") not in map_html.lower()

    report = create_assessment_report(session, tmp_path, "<section><h2>Executive summary</h2><p>Smoke test.</p></section>")
    html_text = Path(report["html_path"]).read_text(encoding="utf-8")
    assert "Mendicant" in html_text
    assert ("mi" + "tsu") not in html_text.lower()
    assert report["pdf_path"], f"PDF conversion failed: {report['conversion_error']}"
    pdf_bytes = Path(report["pdf_path"]).read_bytes()
    assert pdf_bytes.startswith(b"%PDF-")


def test_updater_never_installs_from_pypi():
    pkg_root = Path(mendicant.__file__).resolve().parent
    assert not (pkg_root / "tui" / "updates.py").exists()

    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    project = pyproject["project"]
    assert "entry-points" not in project
    assert project["scripts"] == {"mendicant": "mendicant.__main__:main"}

    forbidden_snippets = (
        "pip install mendicant",
        "pip install --upgrade mendicant",
        '"-m", "pip", "install"',
        "'-m', 'pip', 'install'",
        "PyPI self-update",
    )
    for py_file in pkg_root.rglob("*.py"):
        content = py_file.read_text(encoding="utf-8")
        for snippet in forbidden_snippets:
            assert snippet not in content, f"unexpected self-update pattern in {py_file}: {snippet}"
