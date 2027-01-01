"""Subprocess tests for the standalone stdlib-only legacy JSON exporter."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "export_legacy_json.py"
FAKE_KEY = "sk-test-ABCDEFGHIJKLMNOP1234567890"
FAKE_BEARER = "Bearer tok_1234567890abcdef"


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _make_legacy_tree(tmp_path: Path) -> tuple[Path, Path, dict[Path, tuple[str, int]]]:
    cfg = tmp_path / "legacy-config"
    data = tmp_path / "legacy-data"
    sessions = data / "sessions"
    cfg.mkdir(parents=True, exist_ok=True)
    sessions.mkdir(parents=True, exist_ok=True)

    (cfg / "credentials.json").write_text(
        json.dumps({
            "active_provider": "openai",
            "providers": {
                "openai": {"api_key": FAKE_KEY, "base_url": "https://api.openai.com/v1"},
            },
        }),
        encoding="utf-8",
    )
    (cfg / "settings.json").write_text(
        json.dumps({"theme": "ember", "model": "gpt-test", "authorization": FAKE_BEARER}),
        encoding="utf-8",
    )
    (sessions / "a1b2c3.json").write_text(
        json.dumps({
            "title": "First legacy session",
            "created_at": "2026-01-01T10:00:00Z",
            "updated_at": "2026-01-01T11:00:00Z",
            "model": "gpt-test",
            "messages": [
                {"role": "user", "content": f"Please test with {FAKE_KEY}"},
                {"role": "assistant", "content": "Harmless assistant reply"},
            ],
        }),
        encoding="utf-8",
    )
    (sessions / "d4e5f6.json").write_text(
        json.dumps({
            "title": "Second legacy session",
            "created_at": "2026-01-02T10:00:00Z",
            "updated_at": "2026-01-02T11:00:00Z",
            "model": "local-model",
            "messages": [{"role": "user", "content": "Plain recon question"}],
        }),
        encoding="utf-8",
    )
    (sessions / "broken9.json").write_text("{ not valid json !!!", encoding="utf-8")

    # A symlinked session must be skipped, never dereferenced into archive.
    outside_secret = tmp_path / "outside-secret.txt"
    outside_secret.write_text(FAKE_KEY, encoding="utf-8")
    os.symlink(str(outside_secret), str(sessions / "deadbeef.json"))

    tracked: dict[Path, tuple[str, int]] = {}
    for root in (cfg, data):
        for path in root.rglob("*"):
            if path.is_file() and not path.is_symlink():
                tracked[path] = (_sha256(path), path.stat().st_mtime_ns)
    return cfg, data, tracked


def _run_script(*args: str, cwd: str = "/", clean_env: bool = True) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    if clean_env:
        env.pop("PYTHONPATH", None)
        # Prevent user site or local package injection.
        env["PYTHONNOUSERSITE"] = "1"
    return subprocess.run(
        ["python3", str(SCRIPT), *args],
        cwd=cwd,
        env=env,
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )


def _snapshot_dir(root: Path) -> set[str]:
    return {str(p.relative_to(root)) for p in root.rglob("*")}


def test_help_works_standalone():
    proc = _run_script("--help", cwd="/tmp")
    assert proc.returncode == 0
    assert "--include-secrets" in proc.stdout
    assert "--config-dir" in proc.stdout
    assert "--data-dir" in proc.stdout


def test_default_export_redacts_and_leaves_sources_untouched(tmp_path):
    cfg, data, tracked = _make_legacy_tree(tmp_path)
    before_entries = {root: _snapshot_dir(root) for root in (cfg, data)}
    out = tmp_path / "exports" / "archive1"

    proc = _run_script(
        "--config-dir", str(cfg),
        "--data-dir", str(data),
        "--out", str(out),
        cwd="/",
    )
    assert proc.returncode == 0, proc.stderr

    # Sources unchanged in content, mtime_ns, and directory inventory.
    for path, (digest, mtime_ns) in tracked.items():
        assert _sha256(path) == digest
        assert path.stat().st_mtime_ns == mtime_ns
    for root in (cfg, data):
        assert _snapshot_dir(root) == before_entries[root]

    archive_json_text = (out / "archive.json").read_text(encoding="utf-8")
    archive_md = (out / "archive.md").read_text(encoding="utf-8")
    manifest_text = (out / "manifest.json").read_text(encoding="utf-8")

    for text in (archive_json_text, archive_md, manifest_text):
        assert FAKE_KEY not in text
        assert "ABCDEFGHIJKLMNOP" not in text
        assert FAKE_BEARER not in text

    payload = json.loads(archive_json_text)
    assert payload["include_secrets"] is False
    assert payload["credentials"]["providers"]["openai"]["api_key"] == "<redacted>"
    assert len(payload["sessions"]) == 2

    assert "First legacy session" in archive_md
    assert "Second legacy session" in archive_md
    assert "Message count: 2" in archive_md
    assert "<redacted>" in archive_md
    assert "malformed JSON" in archive_md or "broken9" in archive_md

    manifest = json.loads(manifest_text)
    assert manifest["sources"]["credentials.json"]["sha256"] == tracked[cfg / "credentials.json"][0]
    assert manifest["sources"]["sessions/a1b2c3.json"]["sha256"] == tracked[data / "sessions/a1b2c3.json"][0]
    assert "sessions/broken9.json" in manifest["sources"]
    assert manifest["source_sha256_unchanged"] is True
    assert manifest["warnings"]

    assert stat.S_IMODE((out / "archive.json").stat().st_mode) == 0o600
    assert stat.S_IMODE((out / "archive.md").stat().st_mode) == 0o600
    assert stat.S_IMODE((out / "manifest.json").stat().st_mode) == 0o600


def test_out_inside_source_dir_refused_and_nothing_written(tmp_path):
    cfg, data, tracked = _make_legacy_tree(tmp_path)
    before_cfg = _snapshot_dir(cfg)
    before_data = _snapshot_dir(data)

    for bad_out in (data, data / "export-subdir", cfg, cfg / "nested"):
        proc = _run_script(
            "--config-dir", str(cfg),
            "--data-dir", str(data),
            "--out", str(bad_out),
            cwd="/tmp",
        )
        assert proc.returncode == 2
        assert "source" in proc.stderr.lower() or "legacy" in proc.stderr.lower()

    assert not (data / "export-subdir").exists()
    assert _snapshot_dir(cfg) == before_cfg
    assert _snapshot_dir(data) == before_data
    for path, (digest, mtime_ns) in tracked.items():
        assert _sha256(path) == digest
        assert path.stat().st_mtime_ns == mtime_ns


def test_non_empty_out_requires_force(tmp_path):
    cfg, data, _ = _make_legacy_tree(tmp_path)
    out = tmp_path / "nonempty"
    out.mkdir()
    (out / "existing.txt").write_text("keep me", encoding="utf-8")

    proc = _run_script("--config-dir", str(cfg), "--data-dir", str(data), "--out", str(out))
    assert proc.returncode == 2
    assert not (out / "archive.json").exists()

    proc_force = _run_script("--config-dir", str(cfg), "--data-dir", str(data), "--out", str(out), "--force")
    assert proc_force.returncode == 0
    assert (out / "existing.txt").read_text(encoding="utf-8") == "keep me"
    assert (out / "archive.json").is_file()


def test_include_secrets_json_only_and_markdown_never_raw(tmp_path):
    cfg, data, _ = _make_legacy_tree(tmp_path)
    out = tmp_path / "secret-export"

    proc = _run_script(
        "--config-dir", str(cfg),
        "--data-dir", str(data),
        "--out", str(out),
        "--include-secrets",
        cwd="/tmp",
    )
    assert proc.returncode == 0
    assert "WARNING" in proc.stderr and "--include-secrets" in proc.stderr

    archive_json_text = (out / "archive.json").read_text(encoding="utf-8")
    archive_md = (out / "archive.md").read_text(encoding="utf-8")
    manifest_text = (out / "manifest.json").read_text(encoding="utf-8")

    assert FAKE_KEY in archive_json_text
    assert FAKE_KEY not in archive_md
    assert FAKE_BEARER not in archive_md
    assert FAKE_KEY not in manifest_text
    assert FAKE_BEARER not in manifest_text

    assert stat.S_IMODE((out / "archive.json").stat().st_mode) == 0o600
    assert stat.S_IMODE((out / "manifest.json").stat().st_mode) == 0o600


def test_strict_flag_nonzero_on_malformed(tmp_path):
    cfg, data, _ = _make_legacy_tree(tmp_path)
    out = tmp_path / "strict-out"
    proc = _run_script(
        "--config-dir", str(cfg),
        "--data-dir", str(data),
        "--out", str(out),
        "--strict",
    )
    assert proc.returncode == 1
    assert (out / "archive.json").is_file()


def test_script_has_no_mendicant_imports():
    content = SCRIPT.read_text(encoding="utf-8")
    assert content.startswith("#!/usr/bin/env python3")
    assert "import mendicant" not in content
    assert "from mendicant" not in content
