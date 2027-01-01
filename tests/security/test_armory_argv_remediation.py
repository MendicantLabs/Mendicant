"""Regression tests for F-07: per-tool Armory safety-class overrides.

The report requires armory_safety_class(category_id, tool_id=None) (or an
armory_tool_safety_class(spec) helper) so target-touching osint tools
(katana, tlsx, amass, dnsrecon, dnsenum, fierce) classify as active_recon while
genuine third-party OSINT stays passive. On baseline the tool_id kwarg does not
exist -> RED.
"""
from __future__ import annotations

import pytest

from mendicant.armory.catalog import TOOL_BY_ID
from mendicant.tools.armory_argv import armory_safety_class


@pytest.mark.parametrize("tid", ["katana", "tlsx", "amass", "dnsrecon", "dnsenum", "fierce"])
def test_f07_target_touching_tools_are_active_recon(tid):
    spec = TOOL_BY_ID[tid]
    assert armory_safety_class(spec.category_id, tool_id=spec.id) == "active_recon"


@pytest.mark.parametrize(
    "tid",
    ["subfinder", "assetfinder", "theharvester", "recon-ng", "spiderfoot", "sherlock", "maigret", "dmitry", "whois", "gau", "waybackurls", "cloud-enum", "shodan-cli", "censys-cli", "asnmap", "urlfinder"],
)
def test_f07_third_party_osint_stays_passive(tid):
    """Public third-party dataset/API tools remain passive (documented rationale)."""
    for tid in ["subfinder", "assetfinder", "theharvester", "recon-ng", "spiderfoot", "sherlock", "maigret", "dmitry", "whois", "gau", "waybackurls", "cloud-enum", "shodan-cli", "censys-cli", "asnmap", "urlfinder"]:
        spec = TOOL_BY_ID[tid]
        assert armory_safety_class(spec.category_id, tool_id=spec.id) == "passive"


def test_f07_existing_single_arg_callers_still_work():
    """Back-compat: armory_safety_class(category_id) with no tool_id keeps working."""
    assert armory_safety_class("osint-recon") == "passive"
    assert armory_safety_class("network-mapping") == "active_recon"
    assert armory_safety_class("web-assessment") == "active_recon"
    assert armory_safety_class("exploitation") == "high_impact"


def test_f07_unknown_category_defaults_to_active_recon():
    """Existing default behavior for unmapped categories is preserved."""
    assert armory_safety_class("totally-unknown-category") == "active_recon"