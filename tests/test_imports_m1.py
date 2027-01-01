"""Nmap/Burp/nuclei/CSV/JSON parser and bounded import tests including XXE."""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select

from mendicant.agents.scope import EngagementScope
from mendicant.api.errors import register_error_handlers
from mendicant.api.routers.assets import router as assets_router
from mendicant.db.models import AssetEdge, AssetNode, Engagement, EngagementAsset
from mendicant.db.tx import run_read_tx, run_write_tx
from mendicant.graphs.exploration import coverage
from mendicant.traffic.importer import import_assets_to_graph
from mendicant.traffic.parsers import parse_burp_xml, parse_content, parse_nmap_xml, parse_nuclei_jsonl


NMAP_XML = """<?xml version="1.0" encoding="UTF-8"?>
<nmaprun scanner="nmap">
  <host>
    <address addr="10.40.0.5" addrtype="ipv4"/>
    <hostname name="web.inscope.test" type="PTR"/>
    <ports>
      <port protocol="tcp" portid="80"><state state="open"/><service name="http"/></port>
      <port protocol="tcp" portid="22"><state state="closed"/><service name="ssh"/></port>
    </ports>
  </host>
</nmaprun>
"""

BURP_XML = """<?xml version="1.0"?>
<items>
  <item>
    <host ip="10.40.0.6">app.inscope.test</host>
    <protocol>https</protocol>
    <port>443</port>
    <path>/Login?next=1</path>
    <status>200</status>
  </item>
</items>
"""


@pytest.mark.asyncio
async def test_nmap_and_burp_parse_and_import_scope_and_coverage(session_factory):
    async def seed(s):
        e = Engagement(name="Import task", scope_json={"allowed_networks": ["10.40.0.0/24"], "allowed_domains": ["inscope.test"]})
        s.add(e)
        await s.flush()
        return e.id
    eid = await run_write_tx(session_factory, seed)
    scope = EngagementScope(allowed_networks=["10.40.0.0/24"], allowed_domains=["inscope.test"])

    res = parse_nmap_xml(NMAP_XML)
    out = await import_assets_to_graph(session_factory, res, engagement_id=eid, company="acme", scope=scope)
    assert out["created_assets"] >= 4 and out["edges_created"] >= 3 and out["warnings"] == []

    # Import Burp with scope and out-of-scope domain to verify in_scope=False exclusion.
    res_b = parse_burp_xml(BURP_XML)
    res_b.records.append({"node_type": "domain", "value": "evil.other.test", "metadata": {}, "company": "acme"})
    out_b = await import_assets_to_graph(session_factory, res_b, engagement_id=eid, company="acme", scope=scope)
    assert out_b["skipped_out_of_scope"] >= 1

    async def check(s):
        cov = await coverage(s, eid)
        ea_rows = list((await s.execute(select(EngagementAsset).where(EngagementAsset.engagement_id == eid, EngagementAsset.in_scope.is_(False)))).scalars().all())
        n_edges = (await s.execute(select(func.count()).select_from(AssetEdge))).scalar_one()
        return cov, len(ea_rows), n_edges
    cov, oos_count, n_edges = await run_read_tx(session_factory, check)
    assert cov["in_scope_total"] >= 4
    assert oos_count >= 1
    assert n_edges >= 4
    # Denominator excludes out-of-scope membership even if other task assets tested.
    in_vals = [a["value"] for a in cov["assets"]]
    assert "evil.other.test" not in in_vals
    assert "evil.other.test" in [a["value"] for a in cov["out_of_scope"]]


@pytest.mark.asyncio
async def test_xxe_rejected_no_rows_no_passwd_and_router_400(session_factory):
    app = FastAPI()
    app.state.session_factory = session_factory
    register_error_handlers(app)
    app.include_router(assets_router)
    xxe = b'''<?xml version="1.0"?>
<!DOCTYPE nmaprun [ <!ENTITY xxe SYSTEM "file:///etc/passwd"> ]>
<nmaprun><host><address addr="10.40.0.99" addrtype="ipv4"/><hostname name="&xxe;"/></host></nmaprun>'''

    with pytest.raises(ValueError):
        parse_nmap_xml(xxe)

    async def count_nodes(s):
        return (await s.execute(select(func.count()).select_from(AssetNode))).scalar_one()
    before = await run_read_tx(session_factory, count_nodes)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        r = await client.post("/api/assets/import", json={"format": "nmap_xml", "content": xxe.decode()})
        assert r.status_code == 400
        assert "root:" not in r.text and "/bin/bash" not in r.text
        # Multipart XXE upload also rejected cleanly before DB writes.
        mp = await client.post(
            "/api/assets/import",
            files={"file": ("scan.xml", xxe, "application/xml")},
            data={"format": "nmap_xml"},
        )
        assert mp.status_code == 400

    after = await run_read_tx(session_factory, count_nodes)
    assert after == before


@pytest.mark.asyncio
async def test_nuclei_partial_csv_json_and_multipart_import(session_factory):
    app = FastAPI()
    app.state.session_factory = session_factory
    register_error_handlers(app)
    app.include_router(assets_router)

    jsonl = '{"host":"https://a.example.test/x","ip":"10.50.0.2","info":{"severity":"high"}}\n{bad json\n{"host":"b.example.test"}\n'
    parsed = parse_nuclei_jsonl(jsonl)
    assert len(parsed.warnings) == 1 and "line 2" in parsed.warnings[0]
    summary = await import_assets_to_graph(session_factory, parsed)
    assert summary["created_assets"] >= 3 and summary["warnings"]

    csv_out = parse_content("csv", "type,value,company\nip,192.0.2.10,csvco\ndomain,example.org,csvco\n")
    assert len(csv_out.records) == 2
    j_out = parse_content("json", '{"assets":[{"node_type":"domain","value":"Json.Example.COM."}]}')
    assert j_out.records[0]["value"] == "Json.Example.COM."

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        mp = await client.post(
            "/api/assets/import",
            files={"file": ("scan.nmap", NMAP_XML.encode(), "application/xml")},
            data={"format": "nmap_xml", "company": "upload-co"},
        )
        assert mp.status_code == 200, mp.text
        body = mp.json()["created_assets"]
        assert body >= 4 and mp.json()["warnings"] == []

        js = await client.post("/api/assets/import", json={"format": "json", "content": '[{"type":"ip","value":"192.0.2.55"}]'})
        assert js.status_code == 200 and js.json()["created_assets"] == 1
        bad_fmt = await client.post("/api/assets/import", json={"format": "exe", "content": "x"})
        assert bad_fmt.status_code == 400
