"""Regression tests for PolicyGate hardening (F-01, F-02, F-03, F-05, F-06, F-07).

Each test encodes a verified reproduction row or regression bullet from the
security review report (Mendicant-Security-Remediation-Report.md, sections 3-9).

On the unpatched baseline (5ab00a8) the exploit tests are expected to FAIL
(RED); control tests assert behavior that must NOT regress and stay green.
"""
from __future__ import annotations

import pytest

from mendicant.agents.scope import EngagementScope
from mendicant.armory.catalog import TOOL_BY_ID
from mendicant.tools.armory_argv import armory_safety_class
from mendicant.tools.policy_gate import PolicyContext, PolicyGate

SCOPE = EngagementScope.from_dict(
    {"allowed_networks": ["10.10.0.0/16"], "allowed_domains": ["lab.local"]}
)
PORT_SCOPE = EngagementScope.from_dict(
    {
        "allowed_networks": ["10.10.0.0/16"],
        "allowed_domains": ["lab.local"],
        "allowed_ports": [443],
    }
)


def ctx(scope=SCOPE, mode="guided", always_ask=None):
    return PolicyContext(
        engagement_id="e1",
        scope=scope,
        mode=mode,
        always_ask_categories=always_ask or [],
        revision=1,
    )


@pytest.mark.asyncio
async def test_f01_custom_local_write_bare_ip_out_of_scope_blocked():
    """F-01: custom tool classified local_write must NOT skip scope on bare IPs."""
    pg = PolicyGate(None)
    d = await pg.evaluate(
        tool_name="custom__t",
        args={"u": "192.168.1.5"},
        safety_class="local_write",
        category="custom",
        context=ctx(),
        target_fields=["target", "host", "url"],
    )
    assert not d.allowed
    assert d.blocked_by_scope
    assert d.reason == "out_of_scope"


@pytest.mark.asyncio
async def test_f01_custom_local_write_url_out_of_scope_blocked():
    """F-01: even http(s) URLs must be scope-checked for local_write custom tools."""
    pg = PolicyGate(None)
    d = await pg.evaluate(
        tool_name="custom__t",
        args={"u": "http://192.168.1.5/"},
        safety_class="local_write",
        category="custom",
        context=ctx(),
        target_fields=["target", "host", "url"],
    )
    assert not d.allowed
    assert d.blocked_by_scope


@pytest.mark.asyncio
async def test_f01_custom_in_scope_target_not_blocked():
    """F-01 control: in-scope custom tool target evaluates cleanly (not blocked)."""
    pg = PolicyGate(None)
    d = await pg.evaluate(
        tool_name="custom__t",
        args={"target": "10.10.0.5"},
        safety_class="active_recon",
        category="custom",
        context=ctx(),
        target_fields=["target", "host", "url"],
    )
    assert not d.blocked_by_scope


@pytest.mark.asyncio
async def test_f01_extract_targets_custom_all_strings_scan():
    """F-01: custom__ tools extract targets from ALL string arg values (template placeholders)."""
    from mendicant.tools.policy_gate import extract_targets_extended

    # Bare IP in a non-explicit placeholder key must be found for custom tools.
    got = extract_targets_extended({"u": "192.168.1.5"}, "custom__t")
    assert "192.168.1.5" in got
    # key=value flag form embedded in a value.
    got2 = extract_targets_extended({"u": "--host=192.168.1.5"}, "custom__t")
    assert "192.168.1.5" in got2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "label,tid,args",
    [
        ("nmap argv -iL", "nmap", {"argv": ["-iL", "/workspace/ips.txt"]}),
        ("nmap flags -iL", "nmap", {"flags": {"-iL": "/workspace/ips.txt"}}),
        ("httpx argv -l", "httpx", {"argv": ["-l", "/workspace/urls.txt"]}),
        ("masscan -iL", "masscan", {"argv": ["-iL", "/workspace/ips.txt"]}),
        ("nuclei -l", "nuclei", {"argv": ["-l", "/workspace/urls.txt"]}),
    ],
)
async def test_f02_armory_target_source_list_flags_gated(label, tid, args):
    """F-02: file-based target lists require approval (never silent policy_allow)."""
    pg = PolicyGate(None)
    spec = TOOL_BY_ID[tid]
    d = await pg.evaluate(
        tool_name=f"armory__{tid}",
        args=args,
        safety_class=armory_safety_class(spec.category_id),
        category=spec.category_id,
        context=ctx(),
        target_fields=["target", "url", "host", "ip", "rhost"],
    )
    # Must not be a silent allow: either blocked or explicitly requires approval.
    assert (not d.allowed) or d.requires_approval
    assert d.reason != "policy_allow"


@pytest.mark.asyncio
async def test_f02_armory_random_targets_ir_blocked():
    """F-02: -iR (random internet targets) is fundamentally out-of-scope -> blocked."""
    pg = PolicyGate(None)
    spec = TOOL_BY_ID["nmap"]
    d = await pg.evaluate(
        tool_name="armory__nmap",
        args={"flags": {"-iR": 50}},
        safety_class=armory_safety_class(spec.category_id),
        category=spec.category_id,
        context=ctx(),
        target_fields=["target", "url", "host", "ip", "rhost"],
    )
    assert not d.allowed
    assert d.blocked_by_scope


@pytest.mark.asyncio
async def test_f02_armory_flags_plus_out_of_scope_target_blocked():
    """F-02: flags dict + explicit out-of-scope target must be blocked by scope."""
    pg = PolicyGate(None)
    d = await pg.evaluate(
        tool_name="armory__nmap",
        args={"flags": {"-p": "80"}, "target": "192.168.1.5"},
        safety_class="active_recon",
        category="network-mapping",
        context=ctx(),
        target_fields=["target", "url", "host", "ip", "rhost"],
    )
    assert not d.allowed
    assert d.blocked_by_scope


@pytest.mark.asyncio
async def test_f02_armory_in_scope_target_evaluates_cleanly():
    """F-02 control: legitimate in-scope armory target is not blocked."""
    pg = PolicyGate(None)
    d = await pg.evaluate(
        tool_name="armory__nmap",
        args={"target": "10.10.0.5"},
        safety_class="active_recon",
        category="network-mapping",
        context=ctx(),
        target_fields=["target", "url", "host", "ip", "rhost"],
    )
    assert not d.blocked_by_scope


# --------------------------------------------------------------------------- F-03
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "label,tool,args,sc,cat,tf",
    [
        (
            "http URL port 22",
            "http_request",
            {"url": "http://10.10.0.5:22/"},
            "active_recon",
            "http",
            None,
        ),
        ("bash nmap -p 22", "bash", {"command": "nmap -p 22 10.10.0.5"}, "active_recon", "shell", None),
        ("bash nc port 22", "bash", {"command": "nc -w3 10.10.0.5 22"}, "active_recon", "shell", None),
        (
            "armory flags -p 22",
            "armory__nmap",
            {"flags": {"-p": "22"}, "target": "10.10.0.5"},
            "active_recon",
            "network-mapping",
            ["target", "url", "host", "ip", "rhost"],
        ),
        (
            "armory argv -p 22",
            "armory__nmap",
            {"argv": ["-p", "22", "10.10.0.5"]},
            "active_recon",
            "network-mapping",
            ["target", "url", "host", "ip", "rhost"],
        ),
    ],
)
async def test_f03_allowed_ports_blocks_disallowed_port(label, tool, args, sc, cat, tf):
    """F-03: allowed_ports=[443] must block every disallowed-port bypass row."""
    pg = PolicyGate(None)
    d = await pg.evaluate(
        tool_name=tool,
        args=args,
        safety_class=sc,
        category=cat,
        context=ctx(PORT_SCOPE),
        target_fields=tf,
    )
    assert not d.allowed
    assert d.blocked_by_scope


@pytest.mark.asyncio
async def test_f03_allowed_ports_permits_443_in_argv():
    """F-03 control: allowed port 443 in argv is permitted."""
    pg = PolicyGate(None)
    d = await pg.evaluate(
        tool_name="armory__nmap",
        args={"argv": ["-p", "443", "10.10.0.5"]},
        safety_class="active_recon",
        category="network-mapping",
        context=ctx(PORT_SCOPE),
        target_fields=["target", "url", "host", "ip", "rhost"],
    )
    assert d.allowed
    assert not d.blocked_by_scope


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    ["https://10.10.0.5/", "http://10.10.0.5:443/"],
)
async def test_f03_allowed_ports_positive_controls(url):
    """F-03 positive controls: default-scheme and explicit-443 URLs are allowed."""
    pg = PolicyGate(None)
    d = await pg.evaluate(
        tool_name="http_request",
        args={"url": url},
        safety_class="active_recon",
        category="http",
        context=ctx(PORT_SCOPE),
    )
    assert d.allowed
    assert not d.blocked_by_scope


@pytest.mark.asyncio
async def test_f03_bash_nmap_p443_allowed():
    """F-03 positive control: nmap -p 443 is allowed under allowed_ports=[443]."""
    pg = PolicyGate(None)
    d = await pg.evaluate(
        tool_name="bash",
        args={"command": "nmap -p 443 10.10.0.5"},
        safety_class="active_recon",
        category="shell",
        context=ctx(PORT_SCOPE),
    )
    assert d.allowed
    assert not d.blocked_by_scope


@pytest.mark.asyncio
@pytest.mark.parametrize("spec", ["-p 80,443", "-p 0", "-p 70000"])
async def test_f03_multiport_and_malformed_fail_closed(spec):
    """F-03: multi-port with a disallowed port, and malformed ports, fail closed."""
    pg = PolicyGate(None)
    # Use bash nmap so the port spec is parsed from command text.
    cmd = f"nmap {spec} 10.10.0.5"
    d = await pg.evaluate(
        tool_name="bash",
        args={"command": cmd},
        safety_class="active_recon",
        category="shell",
        context=ctx(PORT_SCOPE),
    )
    assert not d.allowed
    assert d.blocked_by_scope


# --------------------------------------------------------------------------- F-05 (gate level)
@pytest.mark.asyncio
async def test_f05_bash_tool_rule_does_not_waive_high_impact():
    """F-05: a tool-wide bash trusted rule must not auto-approve msfconsole."""
    pg = PolicyGate(None)
    d = await pg.evaluate(
        tool_name="bash",
        args={"command": "msfconsole -r /workspace/e.rc"},
        safety_class="active_recon",
        category="shell",
        context=ctx(),
        trusted_rules=[{"rule_type": "tool", "rule_value": "bash", "tool_name": "bash"}],
    )
    assert not d.allowed or d.requires_approval


@pytest.mark.asyncio
async def test_f05_bash_tool_rule_does_not_waive_package_install():
    """F-05: a tool-wide bash trusted rule must not auto-approve apt-get install."""
    pg = PolicyGate(None)
    d = await pg.evaluate(
        tool_name="bash",
        args={"command": "apt-get install nmap"},
        safety_class="active_recon",
        category="shell",
        context=ctx(),
        trusted_rules=[{"rule_type": "tool", "rule_value": "bash", "tool_name": "bash"}],
    )
    assert not d.allowed or d.requires_approval


@pytest.mark.asyncio
async def test_f05_command_prefix_cannot_waive_obfuscated_url():
    """F-05/F-06: command_prefix rule cannot waive $() obfuscation approval."""
    pg = PolicyGate(None)
    d = await pg.evaluate(
        tool_name="bash",
        args={"command": "curl http://$(cat /workspace/h)"},
        safety_class="active_recon",
        category="shell",
        context=ctx(),
        trusted_rules=[{"rule_type": "command_prefix", "rule_value": "curl", "tool_name": None}],
    )
    assert not d.allowed or d.requires_approval


@pytest.mark.asyncio
async def test_f05_command_prefix_cannot_waive_target_source_flag():
    """F-05: command_prefix rule cannot waive approval for -K config-flag target sourcing."""
    pg = PolicyGate(None)
    d = await pg.evaluate(
        tool_name="bash",
        args={"command": "curl -K /workspace/curl.conf"},
        safety_class="active_recon",
        category="shell",
        context=ctx(),
        trusted_rules=[{"rule_type": "command_prefix", "rule_value": "curl", "tool_name": None}],
    )
    assert not d.allowed or d.requires_approval


@pytest.mark.asyncio
async def test_f05_legit_prefix_rule_still_auto_approves():
    """F-05 control: a legitimate non-obfuscated prefix rule still auto-approves."""
    pg = PolicyGate(None)
    d = await pg.evaluate(
        tool_name="bash",
        args={"command": "nmap -sV 10.10.0.5"},
        safety_class="active_recon",
        category="shell",
        context=ctx(always_ask=["active_recon"]),
        trusted_rules=[{"rule_type": "command_prefix", "rule_value": "nmap -sV", "tool_name": "bash"}],
    )
    # always_ask would require approval, but the bound prefix rule auto-approves.
    assert d.allowed
    assert not d.requires_approval


# --------------------------------------------------------------------------- F-06
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "cmd",
    [
        "/usr/bin/curl http://$(echo 192).168.1.5/",
        "python3 -c \"import urllib.request; urllib.request.urlopen(bytes.fromhex('687474703a2f2f3139322e3136382e312e35'))\"",
        "perl -e \"use Socket; socket(S,2,1,6); connect(S,sockaddr_in(80,inet_aton(pack(\\\"C4\\\",192,168,1,5))))\"",
    ],
)
async def test_f06_opaque_bash_never_silent_allow(cmd):
    """F-06: obfuscated / interpreter-inline bash must require approval, not policy_allow."""
    pg = PolicyGate(None)
    d = await pg.evaluate(
        tool_name="bash",
        args={"command": cmd},
        safety_class="active_recon",
        category="shell",
        context=ctx(),
    )
    assert (not d.allowed) or d.requires_approval


@pytest.mark.asyncio
async def test_f06_clean_path_qualified_url_still_out_of_scope():
    """F-06 control: clean /usr/bin/curl <out-of-scope URL> is blocked by scope."""
    pg = PolicyGate(None)
    d = await pg.evaluate(
        tool_name="bash",
        args={"command": "/usr/bin/curl http://192.168.1.5/"},
        safety_class="active_recon",
        category="shell",
        context=ctx(),
    )
    assert not d.allowed
    assert d.blocked_by_scope


@pytest.mark.asyncio
@pytest.mark.parametrize("cmd", ["ls -la /workspace", "cat notes.txt"])
async def test_f06_pure_local_bash_stays_local(cmd):
    """F-06 control: pure local bash stays local (no opaque-network approval)."""
    pg = PolicyGate(None)
    d = await pg.evaluate(
        tool_name="bash",
        args={"command": cmd},
        safety_class="active_recon",
        category="shell",
        context=ctx(),
    )
    assert d.allowed
    assert not d.requires_approval


# --------------------------------------------------------------------------- F-07
def test_f07_katana_tlsx_classified_active_recon():
    """F-07: target-touching osint tools (katana, tlsx) classify as active_recon."""
    for tid in ("katana", "tlsx"):
        spec = TOOL_BY_ID[tid]
        sc = armory_safety_class(spec.category_id, tool_id=spec.id)
        assert sc == "active_recon", f"{tid} should be active_recon, got {sc}"


def test_f07_target_touching_osint_honors_always_ask():
    """F-07: PolicyGate honors always_ask for target-touching osint tools."""
    import asyncio

    pg = PolicyGate(None)
    for tid in ("katana", "tlsx"):
        spec = TOOL_BY_ID[tid]
        sc = armory_safety_class(spec.category_id, tool_id=spec.id)
        assert sc == "active_recon"
        d = asyncio.run(
            pg.evaluate(
                tool_name=f"armory__{tid}",
                args={"target": "lab.local"},
                safety_class=sc,
                category=spec.category_id,
                context=ctx(always_ask=["active_recon"]),
                target_fields=["target", "url", "host", "ip", "rhost"],
            )
        )
        assert d.requires_approval, f"{tid} should require approval under always_ask"


def test_f07_third_party_osint_stays_passive():
    """F-07 control: genuine third-party/public-dataset OSINT tools stay passive."""
    for tid in ("subfinder", "shodan-cli", "censys-cli", "waybackurls", "gau", "whois"):
        spec = TOOL_BY_ID[tid]
        sc = armory_safety_class(spec.category_id, tool_id=spec.id)
        assert sc == "passive", f"{tid} should stay passive, got {sc}"