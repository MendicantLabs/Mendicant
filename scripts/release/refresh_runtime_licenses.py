#!/usr/bin/env python3
"""Regenerate committed runtime license map from a CLEAN requirements.lock install.

Run with the interpreter of a fresh virtualenv installed ONLY via
`pip install --require-hashes -r requirements.lock` (no dev or mitmproxy extras,
which can upgrade transitive packages like httpx2 to non-lock versions and change
their metadata). Normal SBOM/notice generation never reads local venv metadata;
it uses requirements.lock versions plus the committed map below.
"""

from __future__ import annotations

import json
import re
from importlib import metadata as importlib_metadata
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
OUT = REPO_ROOT / "scripts" / "release" / "runtime_licenses.json"


def _norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _lic(meta) -> str:
    lic = (meta.get("License-Expression") or "").strip() or (meta.get("License") or "").strip()
    if lic and len(lic) < 200:
        return lic
    classifiers = [c.split("::", 1)[1].strip() for c in (meta.get_all("Classifier") or []) if c.startswith("License ::")]
    return "; ".join(classifiers) or (lic.splitlines()[0][:80] if lic else "NOASSERTION")


def main() -> int:
    pins = []
    for line in (REPO_ROOT / "requirements.lock").read_text(encoding="utf-8").splitlines():
        m = re.match(r"^([A-Za-z0-9_.-]+)==([^\s\\]+)", line.strip())
        if m:
            pins.append((_norm(m.group(1)), m.group(2)))
    out = {}
    for name, ver in sorted(set(pins)):
        dist = importlib_metadata.distribution(name)
        if dist.version != ver:
            raise SystemExit(f"installed {name} {dist.version} != lock {ver}; use clean lock-only venv")
        out[name] = {"version": ver, "license": _lic(dist.metadata)}
    OUT.write_text(json.dumps(out, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"wrote {OUT} with {len(out)} lock-pinned entries")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
