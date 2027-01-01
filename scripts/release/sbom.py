#!/usr/bin/env python3
"""Generate CycloneDX 1.5 SBOMs for runtime Python and production npm dependencies.

Python SBOM walks only pyproject [project.dependencies] closure (not dev or
optional extras unless selected transitively). Web SBOM walks package-lock.json
packages excluding dev/devOptional entries, deduplicated by (name, version).

Usage:
  python scripts/release/sbom.py --python-out dist/sbom-python.cdx.json --web-out dist/sbom-web.cdx.json
"""

from __future__ import annotations

import argparse
import json
import re
import uuid
from pathlib import Path
from urllib.parse import quote


REPO_ROOT = Path(__file__).resolve().parents[2]


def _norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _license_text(meta) -> str:
    lic = (meta.get("License-Expression") or "").strip() or (meta.get("License") or "").strip()
    if lic and len(lic) < 200:
        return lic
    classifiers = [c.split("::", 1)[1].strip() for c in (meta.get_all("Classifier") or []) if c.startswith("License ::")]
    return "; ".join(classifiers) or (lic.splitlines()[0][:80] if lic else "NOASSERTION")


def locked_python_pins(lock_name: str = "requirements.lock") -> list[tuple[str, str]]:
    pins: list[tuple[str, str]] = []
    for line in (REPO_ROOT / lock_name).read_text(encoding="utf-8").splitlines():
        m = re.match(r"^([A-Za-z0-9_.-]+)==([^\s\\]+)", line.strip())
        if m:
            pins.append((_norm(m.group(1)), m.group(2)))
    return sorted(set(pins))


LICENSE_MAP_PATH = REPO_ROOT / "scripts" / "release" / "runtime_licenses.json"


def python_runtime_closure() -> dict[str, dict]:
    """Runtime closure from hash-locked requirements.lock pins + committed license map.

    Pure function of committed repository files: never queries local virtualenv
    metadata, so upgrading packages inside a developer `.venv-m2` later (as
    `pip install -e ".[dev]" mitmproxy` can do) never changes SBOM or notices output.
    License map entries are generated offline by refresh_runtime_licenses.py from
    a clean lock-only venv, and version parity with requirements.lock is enforced.
    """
    pins = dict(locked_python_pins("requirements.lock"))
    raw = json.loads(LICENSE_MAP_PATH.read_text(encoding="utf-8"))
    if set(raw) != set(pins):
        raise ValueError(f"runtime_licenses.json package set mismatch with requirements.lock: {set(raw) ^ set(pins)}")
    seen: dict[str, dict] = {}
    for name, version in sorted(pins.items()):
        entry = raw[name]
        if str(entry.get("version")) != version:
            raise ValueError(f"runtime_licenses.json version mismatch for {name}: {entry.get('version')} != lock {version}")
        purl = f"pkg:pypi/{quote(name, safe='')}@{version}"
        seen[name] = {
            "type": "library",
            "bom-ref": purl,
            "name": name,
            "version": version,
            "purl": purl,
            "licenses": [{"license": {"name": str(entry.get("license") or "NOASSERTION")}}],
            "scope": "required",
        }
    return dict(sorted(seen.items()))


def web_production_components() -> list[dict]:
    lock = json.loads((REPO_ROOT / "web" / "package-lock.json").read_text(encoding="utf-8"))
    pkgs = lock.get("packages") or {}
    out: dict[str, dict] = {}
    for key, info in pkgs.items():
        if not key or info.get("dev") is True or info.get("devOptional") is True:
            continue
        name = key.split("node_modules/")[-1]
        version = str(info.get("version") or "")
        if not version:
            continue
        enc = quote(name, safe="@/") if "/" in name else quote(name, safe="")
        purl = f"pkg:npm/{enc}@{version}"
        out[f"{name}@{version}"] = {
            "type": "library",
            "bom-ref": purl,
            "name": name,
            "version": version,
            "purl": purl,
            "licenses": [{"license": {"name": str(info.get("license") or "NOASSERTION")}}],
            "scope": "required",
        }
    return [out[k] for k in sorted(out)]


def build_sbom(components: list[dict], label: str) -> dict:
    serial_src = f"mendicant-{label}:" + json.dumps([(c["name"], c["version"]) for c in components])
    uid = uuid.uuid5(uuid.NAMESPACE_URL, serial_src)
    return {
        "$schema": "http://cyclonedx.org/schema/bom-1.5.schema.json",
        "bomFormat": "CycloneDX",
        "specVersion": "1.5",
        "serialNumber": f"urn:uuid:{uid}",
        "version": 1,
        "metadata": {
            "component": {"type": "application", "bom-ref": f"mendicant-{label}", "name": f"mendicant-{label}"},
            "tools": [{"vendor": "mendicant", "name": "scripts/release/sbom.py"}],
        },
        "components": [{k: v for k, v in c.items() if not k.startswith("mendicant_")} for c in components],
    }


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--python-out", default="")
    p.add_argument("--web-out", default="")
    args = p.parse_args(argv)
    py_comps = list(python_runtime_closure().values())
    web_comps = web_production_components()
    py_bom = build_sbom(py_comps, "python-runtime")
    web_bom = build_sbom(web_comps, "web-production")
    if args.python_out:
        Path(args.python_out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.python_out).write_text(json.dumps(py_bom, indent=2) + "\n", encoding="utf-8")
    if args.web_out:
        Path(args.web_out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.web_out).write_text(json.dumps(web_bom, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"python_components": len(py_comps), "web_production_components": len(web_comps)}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
