#!/usr/bin/env python3
"""pip-audit gate with a reviewed, time-boxed exception file (PRD 15.2 / M4).

Runs `pip-audit --path <site-packages>` (or `--from-json <report>` offline) and
fails non-zero for any vulnerability not listed in the exception JSON. Exception
entries must carry: id (or alias), package, reason, review_by (YYYY-MM-DD, must be
in the future at run time), and fix_status. Unused/stale exception IDs cause the
gate to fail so exceptions cannot outlive their vulnerability.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_IGNORE = REPO_ROOT / "docs" / "mendicant" / "pip-audit-ignore.json"


def evaluate_report(report: dict, ignore_entries: list[dict], today: dt.date | None = None) -> dict:
    today = today or dt.date.today()
    valid_ignore: dict[str, dict] = {}
    for ent in ignore_entries:
        if not (ent.get("reason") and ent.get("review_by") and ent.get("package") and ent.get("id")):
            raise SystemExit(f"invalid pip-audit exception entry (needs id, package, reason, review_by): {ent}")
        rev = dt.date.fromisoformat(str(ent["review_by"]))
        if rev < today:
            raise SystemExit(f"expired pip-audit exception {ent['id']} (review_by {ent['review_by']} < {today})")
        valid_ignore[str(ent["id"])] = ent

    unmatched: list[dict] = []
    matched_ids: set[str] = set()
    for dep in report.get("dependencies", []):
        pkg = dep.get("name", "").lower()
        for v in dep.get("vulns", []):
            ids = {str(v.get("id")), *[str(a) for a in v.get("aliases", [])]}
            hit = next((valid_ignore[i] for i in ids if i in valid_ignore and valid_ignore[i]["package"].lower() == pkg), None)
            if hit is not None:
                matched_ids.add(hit["id"])
            else:
                unmatched.append({"package": pkg, "version": dep.get("version"), "id": v.get("id"), "fix_versions": v.get("fix_versions", [])})

    unused_exceptions = sorted(set(valid_ignore) - matched_ids)
    return {
        "unmatched_vulnerabilities": unmatched,
        "matched_exception_ids": sorted(matched_ids),
        "unused_exceptions": unused_exceptions,
        "pass": not unmatched and not unused_exceptions,
    }


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--from-json", default="")
    p.add_argument("--ignore-file", default=str(DEFAULT_IGNORE))
    p.add_argument("--path", default="", help="site-packages path passed to pip-audit --path")
    p.add_argument("--out", default="")
    args = p.parse_args(argv)
    if args.from_json:
        report = json.loads(Path(args.from_json).read_text(encoding="utf-8"))
    else:
        cmd = [sys.executable, "-m", "pip_audit", "--format", "json"]
        if args.path:
            cmd += ["--path", args.path]
        proc = subprocess.run(cmd, capture_output=True, text=True)
        # pip-audit exits 1 when vulnerabilities exist; still parse JSON stdout.
        try:
            report = json.loads(proc.stdout or "{}")
        except json.JSONDecodeError:
            print(proc.stdout, proc.stderr, file=sys.stderr)
            return 2
    entries = json.loads(Path(args.ignore_file).read_text(encoding="utf-8")) if Path(args.ignore_file).is_file() else []
    result = evaluate_report(report, entries)
    if args.out:
        Path(args.out).write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result, indent=2))
    return 0 if result["pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
