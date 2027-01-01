"""Regression tests for the F-01 / F-07 execution-layer fixes in runtime.py.

Covers what the gate-level tests cannot reach on their own:
- list_tool_defs classification of custom tools (unmapped categories must
  default to active_recon, never local_write) and per-tool Armory safety
  classes + low_impact (F-07 spec.id wiring).
- The _check_argv_scope execution backstop: every target-like token in the
  final argv (bare IPs incl. hex/decimal encodings, CIDRs, host:port pairs,
  common-TLD domains, URLs) is scope-checked -- not just http(s) URLs --
  while flags, counters, and file-extension arguments stay untouched.

On the unpatched baseline these are RED: custom tools default to local_write,
Armory defs ignore the per-tool overrides (low_impact=True everywhere), and
the argv backstop only inspects http(s) URLs.
"""
from __future__ import annotations

import uuid

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from mendicant.agents.scope import EngagementScope
from mendicant.armory.catalog import TOOL_BY_ID
from mendicant.db.base import make_engine
from mendicant.db.migrate import async_upgrade_database
from mendicant.db.models import CustomTool
from mendicant.tools.runtime import RealToolRuntime, _check_argv_scope

SCOPE = EngagementScope.from_dict(
    {"allowed_networks": ["10.10.0.0/16"], "allowed_domains": ["lab.local"]}
)


def _scope_check(target: str) -> bool:
    return SCOPE.allows(target)


# ------------------------------------------------------------- argv backstop
@pytest.mark.asyncio
async def test_f01_backstop_blocks_out_of_scope_bare_ip():
    """The report's exploit: bare IP target in custom-tool argv, no URL scheme."""
    assert await _check_argv_scope(["curl", "10.0.0.5"], _scope_check) == "10.0.0.5"


@pytest.mark.asyncio
async def test_f01_backstop_blocks_hex_and_decimal_ip_encodings():
    """Integer/hex IP literals resolve to the same out-of-scope target."""
    # 10.0.0.5 == 0x0A000005 == 167772165
    assert await _check_argv_scope(["curl", "0x0a000005"], _scope_check) is not None
    assert await _check_argv_scope(["curl", "167772165"], _scope_check) is not None


@pytest.mark.asyncio
async def test_f01_backstop_blocks_out_of_scope_cidr_and_hostport():
    assert await _check_argv_scope(["nmap", "10.0.0.0/8"], _scope_check) is not None
    assert await _check_argv_scope(["curl", "192.168.1.5:8080"], _scope_check) is not None
    assert await _check_argv_scope(["curl", "out-of-scope.local"], _scope_check) is not None


@pytest.mark.asyncio
async def test_f01_backstop_still_blocks_out_of_scope_urls():
    """The original URL-only behaviour must not regress."""
    bad = await _check_argv_scope(["curl", "http://192.168.1.5/x"], _scope_check)
    assert bad is not None


@pytest.mark.asyncio
async def test_f01_backstop_permits_in_scope_targets():
    assert await _check_argv_scope(["curl", "http://10.10.0.5/x"], _scope_check) is None
    assert await _check_argv_scope(["nmap", "-sV", "10.10.0.5"], _scope_check) is None
    assert await _check_argv_scope(["host", "lab.local"], _scope_check) is None


@pytest.mark.asyncio
async def test_f01_backstop_ignores_flags_counters_and_filenames():
    """No false positives on legitimate non-target argv tokens."""
    argv = ["curl", "-sV", "--timeout", "120", "-o", "results.txt", "scan.json", "notes.md"]
    assert await _check_argv_scope(argv, _scope_check) is None


# ------------------------------------------------------- list_tool_defs wiring
async def _runtime(tmp_path):
    url = f"sqlite+aiosqlite:///{tmp_path / 'rt.db'}"
    await async_upgrade_database(url)
    engine = make_engine(url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    return RealToolRuntime(factory), engine


@pytest.mark.asyncio
async def test_f01_unmapped_custom_category_defaults_active_recon(tmp_path):
    """Custom tools must not be classified local_write (scope-check bypass)."""
    url = f"sqlite+aiosqlite:///{tmp_path / 'rt.db'}"
    await async_upgrade_database(url)
    engine = make_engine(url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    rt = RealToolRuntime(factory)
    try:
        async with factory() as s:
            s.add(
                CustomTool(
                    id=str(uuid.uuid4()),
                    name="curlprobe",
                    description="probe a URL",
                    category="custom",
                    executable="curl",
                    argv_template=["-s", "{url}"],
                    input_schema={"type": "object", "properties": {"url": {"type": "string"}}},
                )
            )
            await s.commit()
        defs = await rt.list_tool_defs(apply_readiness=False)
        custom = next(d for d in defs if d.name == "custom__curlprobe")
        assert custom.safety_class == "active_recon"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_f07_armory_defs_carry_per_tool_class_and_low_impact(tmp_path):
    """katana/tlsx classify active_recon + not low-impact; passive OSINT stays."""
    rt, engine = await _runtime(tmp_path)
    try:
        defs = {d.name: d for d in await rt.list_tool_defs(apply_readiness=False)}
        katana = defs["armory__katana"]
        assert katana.safety_class == "active_recon"
        assert katana.low_impact is False
        tlsx = defs["armory__tlsx"]
        assert tlsx.safety_class == "active_recon"
        assert tlsx.low_impact is False
        # Genuine third-party OSINT stays passive and low-impact.
        assert TOOL_BY_ID["subfinder"].category_id == "osint-recon"
        subfinder = defs["armory__subfinder"]
        assert subfinder.safety_class == "passive"
        assert subfinder.low_impact is True
    finally:
        await engine.dispose()