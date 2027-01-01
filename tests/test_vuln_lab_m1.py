"""Unit tests for the local loopback vulnerable lab used in M1/M3 E2E gates."""

from __future__ import annotations

import urllib.error
import urllib.request

from tests.lab.vuln_lab import LAB_FLAG, VulnerableLab


def _get(url: str) -> tuple[int, str]:
    try:
        with urllib.request.urlopen(url, timeout=5) as resp:
            return resp.status, resp.read().decode()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode()


def test_vuln_lab_idor_xss_patch_toggle_and_counters() -> None:
    with VulnerableLab() as lab:
        assert lab.base_url.startswith("http://127.0.0.1:")
        st, body = _get(f"{lab.base_url}/api/items/2")
        assert st == 200 and LAB_FLAG in body
        st, body = _get(f"{lab.base_url}/search?q=<script>alert(1)</script>")
        assert st == 200 and "<script>alert(1)</script>" in body
        lab.set_patched(True)
        st, _ = _get(f"{lab.base_url}/api/items/2")
        assert st == 403
        st, body = _get(f"{lab.base_url}/search?q=<script>alert(1)</script>")
        assert st == 200 and "&lt;script&gt;" in body
        assert lab.hit_count("/api/items/2") == 2
