"""Versioned, exact-image capability manifests derived from the Armory catalog.

Manifests are passive build contracts. They never probe Docker or the host. Live
readiness checks separately verify the selected task executor before Start.
"""

from __future__ import annotations

import hashlib
import json
from importlib import resources
from pathlib import Path
from typing import Any

from mendicant.armory.catalog import TOOLS

SCHEMA_VERSION = 1
MANIFEST_VERSION = "2026.12.30.1"
DEFAULT_IMAGE = "mendicant/sandbox:0.2.0a1"
MANIFEST_RESOURCE = "mendicant-sandbox-0.2.0a1.json"

_ASNMAP_SHA256 = {
    "amd64": "38c732ceb6832c00475111a7972e67ba8e5012b9ea4f776108fe38198289d667",
    "arm64": "ef46f6d4c98e663bed8043211e0057b3ba98d281161395349dcb030acb69f501",
}
_CENSYS_WHEEL_SHA256 = "18280ad81a5f22892c0506def8551813991d6a3b227da5803c3f6eb4081997d7"
_RAW_NETWORK_TOOLS = {"fping", "masscan", "nmap"}
_INSTALLED_RELEASES = {
    "asnmap": {
        "version": "1.2.0",
        "install": {
            "kind": "github-release",
            "source": "https://github.com/projectdiscovery/asnmap/releases/download/v1.2.0",
            "sha256": dict(_ASNMAP_SHA256),
        },
    },
    "censys-cli": {
        "version": "2.3.0",
        "install": {
            "kind": "isolated-python-venv",
            "path": "/opt/mendicant-censys",
            "package": "censys",
            "wheel_sha256": _CENSYS_WHEEL_SHA256,
        },
        "credential_references": ["env:CENSYS_API_ID", "env:CENSYS_API_SECRET"],
    },
    "httpx": {
        "version": "1.13.1",
        "install": {
            "kind": "github-release",
            "source": "https://github.com/projectdiscovery/httpx/releases/download/v1.13.1",
            "sha256": {
                "amd64": "04c90929d8b20afec1ba859036beb86277cefa91e48adeff770137c9b37a9866",
                "arm64": "b31b6dab655705187cd739423125726f569286dbe11f320483e3352fa1a54e91",
            },
        },
    },
    "nuclei": {
        "version": "3.11.1",
        "install": {
            "kind": "github-release",
            "source": "https://github.com/projectdiscovery/nuclei/releases/download/v3.11.1",
            "sha256": {
                "amd64": "ea63d4ae232808cd7c6bc00d0142428e231fab59dae01042246097d195835ab6",
                "arm64": "8044e3d9768ba0a744b2872c1a87e813006f013da97ca9f50f7661a4203bec07",
            },
        },
    },
}
_EXTRA_EXECUTABLES = {
    "censys-cli": ["censys"],
    "asnmap": ["asnmap"],
    "fping": ["fping"],
    "httpx": ["httpx"],
    "nuclei": ["nuclei"],
}


def _catalog_digest() -> str:
    payload = [
        {
            "id": spec.id,
            "executables": list(spec.executables),
            "packages": spec.packages,
            "install_methods": [
                {
                    "kind": method.kind,
                    "package": method.package,
                    "executable": method.executable,
                    "source": method.source,
                }
                for method in spec.install_methods
            ],
        }
        for spec in TOOLS
    ]
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def _apt_packages() -> set[str]:
    dockerfile = Path(__file__).resolve().parents[2] / "docker" / "sandbox-packages.txt"
    try:
        return {
            line.strip()
            for line in dockerfile.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        }
    except OSError:
        # Installed wheels use the checked-in static manifest, not generation.
        return set()


def build_default_manifest() -> dict[str, Any]:
    apt = _apt_packages()
    entries: dict[str, Any] = {}
    for spec in TOOLS:
        release = _INSTALLED_RELEASES.get(spec.id)
        apt_package = spec.packages.get("apt-get", "")
        if spec.id not in _EXTRA_EXECUTABLES and apt_package not in apt:
            continue
        network_modes = ["bridge_egress"] if spec.id in _RAW_NETWORK_TOOLS else ["bridge_egress", "proxy_only"]
        entry: dict[str, Any] = {
            "executables": list(spec.executables),
            "version": (release or {}).get("version") or "debian-bookworm",
            "install": (release or {}).get("install") or {
                "kind": "apt",
                "package": apt_package or spec.id,
                "release": "debian-bookworm",
            },
            "credential_references": list((release or {}).get("credential_references") or []),
            "network_modes": network_modes,
            "required_capabilities": ["NET_RAW"] if spec.id in _RAW_NETWORK_TOOLS else [],
        }
        entries[spec.id] = entry
    return {
        "schema_version": SCHEMA_VERSION,
        "manifest_version": MANIFEST_VERSION,
        "image": DEFAULT_IMAGE,
        "catalog_sha256": _catalog_digest(),
        "builtins": {
            "bash": {"executables": ["sh"], "network_modes": ["bridge_egress", "proxy_only"]},
            "http_request": {
                "control_route": "/v1/listeners/{task_id}/http",
                "network_modes": ["bridge_egress", "proxy_only"],
            },
        },
        "tools": dict(sorted(entries.items())),
    }


def validate_manifest(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict) or value.get("schema_version") != SCHEMA_VERSION:
        raise ValueError("unsupported capability manifest schema")
    if not isinstance(value.get("manifest_version"), str) or not value["manifest_version"]:
        raise ValueError("manifest_version is required")
    if not isinstance(value.get("image"), str) or not value["image"]:
        raise ValueError("image is required")
    specs = {spec.id: spec for spec in TOOLS}
    tools = value.get("tools")
    if not isinstance(tools, dict):
        raise ValueError("tools must be an object")
    for tool_id, entry in tools.items():
        if tool_id not in specs or not isinstance(entry, dict):
            raise ValueError(f"unknown or invalid tool entry: {tool_id}")
        executables = entry.get("executables")
        if not isinstance(executables, list) or not executables:
            raise ValueError(f"executables missing for {tool_id}")
        if any(exe not in specs[tool_id].executables for exe in executables):
            raise ValueError(f"executable does not match catalog for {tool_id}")
        modes = entry.get("network_modes")
        if not isinstance(modes, list) or not set(modes).issubset({"bridge_egress", "proxy_only"}):
            raise ValueError(f"invalid network modes for {tool_id}")
        refs = entry.get("credential_references") or []
        if not isinstance(refs, list) or any(not isinstance(ref, str) or not ref.startswith("env:") for ref in refs):
            raise ValueError(f"invalid credential references for {tool_id}")
    return value


def load_manifest(image: str) -> dict[str, Any] | None:
    """Load only an exact image match. Unknown images never inherit defaults."""
    if image != DEFAULT_IMAGE:
        return None
    try:
        text = resources.files("mendicant.armory").joinpath("image_manifests", MANIFEST_RESOURCE).read_text(encoding="utf-8")
        value = validate_manifest(json.loads(text))
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return None
    return value if value.get("image") == image else None


def manifest_binary_inventory(image: str) -> dict[str, bool] | None:
    manifest = load_manifest(image)
    if manifest is None:
        return None
    installed = {
        executable
        for entry in manifest["tools"].values()
        for executable in entry["executables"]
    }
    return {
        spec.executables[0]: spec.executables[0] in installed
        for spec in TOOLS
        if spec.executables
    }


__all__ = [
    "DEFAULT_IMAGE",
    "MANIFEST_VERSION",
    "SCHEMA_VERSION",
    "build_default_manifest",
    "load_manifest",
    "manifest_binary_inventory",
    "validate_manifest",
]
