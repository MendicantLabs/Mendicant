"""Mendicant security assessment framework."""

from __future__ import annotations

import re
from importlib import metadata
from pathlib import Path

_VERSION_RE = re.compile(
    r"v?(\d+(?:\.\d+){1,3}(?:(?:a|b|rc)\d+)?(?:[-+][A-Za-z0-9.-]+)?)"
)


def _read_version() -> str:
    version_file = Path(__file__).with_name("version.txt")
    if version_file.is_file():
        match = _VERSION_RE.search(version_file.read_text(encoding="utf-8"))
        if match is None:
            raise RuntimeError("version.txt does not contain a valid version.")
        return match.group(1)
    try:
        return metadata.version("mendicant")
    except metadata.PackageNotFoundError:
        return "0.0.0+unknown"


__version__ = _read_version()
