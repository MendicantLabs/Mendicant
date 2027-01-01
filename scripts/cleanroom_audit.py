#!/usr/bin/env python3
"""Clean-room provenance and runtime-license audit (M4 deliverable)."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts" / "release"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import sbom as _sbom  # noqa: E402
from supply_chain_inventory import COPYLEFT_RE, build_report  # noqa: E402

_LEGACY_BRAND = "mit" + "su"
_REF_NAMES = ("scope" + "weaver", "scope" + "-" + "weaver", "art" + "ex")
_REF_ALTERNATION = "|".join(re.escape(name) for name in _REF_NAMES)
REF_RE = re.compile("|".join([_REF_ALTERNATION, re.escape(_LEGACY_BRAND)]), re.I)
BRAND_RE = re.compile(re.escape(_LEGACY_BRAND), re.I)
FORBIDDEN_IMPORT_RE = re.compile(
    r"^\s*(import|from)\s+.*(?:" + _REF_ALTERNATION + r")", re.I | re.M
)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--json-out", default="")
    args = p.parse_args(argv)
    proc = subprocess.run(["git", "ls-files"], cwd=REPO_ROOT, capture_output=True, text=True)
    if proc.returncode == 0 and proc.stdout.strip():
        tracked = proc.stdout.split()
    else:
        # Deploy zips are git-archive exports without .git; walk source/doc files
        # while skipping virtualenvs, build dirs, and node_modules.
        skip_dirs = {".git", "node_modules", "dist", "build", "__pycache__", ".pytest_cache", ".ruff_cache", ".next", "test-results", "playwright-report"}
        tracked = []
        for root, dirs, files in os.walk(REPO_ROOT):
            dirs[:] = [d for d in dirs if d not in skip_dirs and not d.startswith(".venv") and not d.startswith("venv")]
            for fn in files:
                full = Path(root) / fn
                rel = full.relative_to(REPO_ROOT).as_posix()
                if full.suffix in (".whl", ".zip", ".tar", ".gz", ".png", ".jpg", ".webp", ".ico", ".woff", ".woff2", ".pdf"):
                    continue
                tracked.append(rel)
        tracked.sort()
    ref_files = {}
    for rel in tracked:
        fpath = REPO_ROOT / rel
        if not fpath.is_file() or rel.startswith("web/package-lock.json"):
            continue
        try:
            txt = fpath.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        if REF_RE.search(txt):
            ref_files[rel] = len(REF_RE.findall(txt))

    unexpected_ref_files = sorted(ref_files)
    code_scan_dirs = [REPO_ROOT / "mendicant", REPO_ROOT / "web" / "src"]
    forbidden_import_hits = []
    legacy_brand_hits = []
    for d in code_scan_dirs:
        for f in d.rglob("*"):
            if f.suffix not in (".py", ".ts", ".tsx"):
                continue
            txt = f.read_text(encoding="utf-8", errors="ignore")
            if FORBIDDEN_IMPORT_RE.search(txt):
                forbidden_import_hits.append(str(f.relative_to(REPO_ROOT)))
            if BRAND_RE.search(txt):
                legacy_brand_hits.append(str(f.relative_to(REPO_ROOT)))

    inv = build_report()
    allow_path = REPO_ROOT / "docs" / "mendicant" / "supply-chain-allowlist.json"
    allowlist = json.loads(allow_path.read_text()) if allow_path.exists() else []
    unreviewed_py_flags = sorted(set(inv["flagged"]) - set(allowlist))

    py_runtime = _sbom.python_runtime_closure()
    web_runtime = _sbom.web_production_components()
    py_copyleft = [c["name"] for c in py_runtime.values() if COPYLEFT_RE.search(c["licenses"][0]["license"]["name"])]
    web_copyleft = [c["name"] for c in web_runtime if COPYLEFT_RE.search(c["licenses"][0]["license"]["name"])]

    result = {
        "tracked_files_scanned": len(tracked),
        "reference_mention_files": ref_files,
        "unexpected_reference_mention_files": unexpected_ref_files,
        "forbidden_reference_import_files": forbidden_import_hits,
        "legacy_brand_files_in_code": legacy_brand_hits,
        "python_full_inventory_distributions": len(inv["distributions"]),
        "python_full_inventory_allowlisted_review_items": inv.get("reviewed_residual_risk", allowlist),
        "python_full_inventory_unreviewed_copyleft": unreviewed_py_flags,
        "python_runtime_sbom_components": len(py_runtime),
        "python_runtime_copyleft_hits_all": py_copyleft,
        "python_runtime_unreviewed_copyleft": sorted(set(py_copyleft) - set(allowlist)),
        "python_runtime_reviewed_allowlisted_copyleft": sorted(set(py_copyleft) & set(allowlist)),
        "web_prod_sbom_components": len(web_runtime),
        "web_prod_copyleft_hits_all": web_copyleft,
        "web_prod_unreviewed_copyleft": sorted(set(web_copyleft) - set(allowlist)),
    }
    result["pass"] = not (unexpected_ref_files or forbidden_import_hits or legacy_brand_hits or unreviewed_py_flags or result["python_runtime_unreviewed_copyleft"] or result["web_prod_unreviewed_copyleft"])
    if args.json_out:
        Path(args.json_out).write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result, indent=2))
    return 0 if result["pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
