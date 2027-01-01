"""Regression tests for M4-R2 fixes (Docker webbuild openapi.json, CTE bounds, bench teardown)."""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path

import pytest

from scripts.benchmark_m4 import _stop_serve_safely

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_dockerfile_app_copies_root_openapi_for_webbuild():
    text = (REPO_ROOT / "docker" / "Dockerfile.app").read_text(encoding="utf-8")
    webbuild_block = text.split("AS webbuild", 1)[1].split("\nFROM ", 1)[0]
    assert "WORKDIR /src/web" in webbuild_block
    # Must copy root openapi.json to /src/openapi.json before npm run build.
    assert "COPY openapi.json /src/openapi.json" in webbuild_block
    assert webbuild_block.index("COPY openapi.json /src/openapi.json") < webbuild_block.index("RUN npm run build")

    # .dockerignore must not filter root openapi.json out of the build context.
    ignore_lines = [
        line.strip() for line in (REPO_ROOT / ".dockerignore").read_text().splitlines()
        if line.strip() and not line.startswith("#")
    ]
    assert "openapi.json" not in ignore_lines and "*.json" not in ignore_lines and "/" not in ignore_lines
    assert (REPO_ROOT / "openapi.json").is_file()


def test_webbuild_src_layout_openapi_sync_contract():
    """Verify Dockerfile COPY target matches check-openapi-sync.mjs lookup without Node deps.

    Default Gate 3A runs pytest from a Python-only venv before npm ci may have run,
    so this test never depends on web/node_modules. Full npm build in this exact
    /src layout was also verified separately during M4-R2 development.
    """
    sync_src = (REPO_ROOT / "web" / "scripts" / "check-openapi-sync.mjs").read_text(encoding="utf-8")
    # Script computes root = web/ dir from its own URL, then reads join(root, '..', 'openapi.json').
    assert "join(root, '..', 'openapi.json')" in sync_src

    # Mirror Dockerfile path math: WORKDIR /src/web + COPY openapi.json /src/openapi.json.
    workdir = Path("/src/web")
    script_path = workdir / "scripts" / "check-openapi-sync.mjs"
    # fileURLToPath(new URL('..', ...)) of <workdir>/scripts/check-openapi-sync.mjs -> <workdir>/
    root_dir = script_path.parent.parent
    resolved_spec = root_dir.parent / "openapi.json"
    assert resolved_spec == Path("/src/openapi.json")
    assert (REPO_ROOT / "openapi.json").is_file()


@pytest.mark.asyncio
async def test_bounded_cte_handles_cycles_shortest_depth(tmp_path: Path):
    from mendicant.db.base import make_engine, session_factory as make_sf
    from mendicant.db.migrate import upgrade_database
    from mendicant.db.models import AssetEdge, AssetNode, Engagement, ExplorationEdge, Fact, Goal, Intent
    from mendicant.db.tx import run_read_tx
    from mendicant.graphs.exploration import asset_subtree, exploration_descendants, exploration_graph

    db_path = tmp_path / "cte.db"
    await asyncio.to_thread(upgrade_database, str(db_path))
    engine = make_engine(f"sqlite+aiosqlite:///{db_path}")
    sf = make_sf(engine)
    eid = "77777777-7777-4777-8777-777777777777"
    g0, i1, i2, f1 = ("g" * 35 + "0"), ("i" * 35 + "1"), ("i" * 35 + "2"), ("f" * 35 + "1")
    a = [f"aaaaaaaa-aaaa-4aaa-8aaa-{k:012d}" for k in range(5)]
    try:

        async with engine.begin() as conn:
            await conn.execute(Engagement.__table__.insert(), [{"id": eid, "name": "cte t", "status": "draft", "scope_json": {}}])
            await conn.execute(AssetNode.__table__.insert(), [{"id": aid, "node_type": "ip", "value": f"10.9.9.{k + 1}"} for k, aid in enumerate(a)])
            # Cycle A0->A1->A2->A0 plus branches to A3, A4.
            await conn.execute(AssetEdge.__table__.insert(), [
                {"src_id": a[0], "dst_id": a[1], "edge_type": "t"},
                {"src_id": a[1], "dst_id": a[2], "edge_type": "t"},
                {"src_id": a[2], "dst_id": a[0], "edge_type": "t"},
                {"src_id": a[2], "dst_id": a[3], "edge_type": "t"},
                {"src_id": a[3], "dst_id": a[4], "edge_type": "t"},
            ])
            await conn.execute(Goal.__table__.insert(), [{"id": g0, "engagement_id": eid, "title": "root goal", "status": "open"}])
            await conn.execute(Intent.__table__.insert(), [
                {"id": i1, "engagement_id": eid, "instruction": "one", "status": "draft"},
                {"id": i2, "engagement_id": eid, "instruction": "two", "status": "draft"},
            ])
            await conn.execute(Fact.__table__.insert(), [{"id": f1, "engagement_id": eid, "statement": "fact one"}])
            await conn.execute(ExplorationEdge.__table__.insert(), [
                {"id": "e1", "engagement_id": eid, "src_type": "goal", "src_id": g0, "dst_type": "intent", "dst_id": i1, "relation": "spawns"},
                {"id": "e2", "engagement_id": eid, "src_type": "intent", "src_id": i1, "dst_type": "fact", "dst_id": f1, "relation": "yields"},
                # Cycle back to start goal plus branch to depth 3 intent i2.
                {"id": "e3", "engagement_id": eid, "src_type": "fact", "src_id": f1, "dst_type": "goal", "dst_id": g0, "relation": "proves"},
                {"id": "e4", "engagement_id": eid, "src_type": "fact", "src_id": f1, "dst_type": "intent", "dst_id": i2, "relation": "derived_from"},
            ])

        rows = await run_read_tx(sf, lambda s: asset_subtree(s, a[0], max_depth=8))
        depths = {r["asset_id"]: r["depth"] for r in rows}
        assert a[0] not in depths  # root excluded
        assert depths == {a[1]: 1, a[2]: 2, a[3]: 3, a[4]: 4}
        assert len(rows) == 4

        desc = await run_read_tx(sf, lambda s: exploration_descendants(s, eid, "goal", g0, max_depth=4))
        dmap = {(r["node_type"], r["node_id"]): r["depth"] for r in desc}
        assert len(desc) == len(dmap) == 3
        assert ("goal", g0) not in dmap
        assert dmap[("intent", i1)] == 1 and dmap[("fact", f1)] == 2 and dmap[("intent", i2)] == 3

        graph = await run_read_tx(sf, lambda s: exploration_graph(s, eid, root_type="goal", root_id=g0, max_depth=2, limit=100))
        gdepth = {n["id"]: n["depth_hint"] for n in graph["nodes"]}
        assert gdepth[g0] == 0 and gdepth[i1] == 1 and gdepth[f1] == 2
        assert i2 not in gdepth  # depth 3 outside max_depth=2
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_benchmark_stop_serve_escalates_sigkill():
    class FakeSrvTimeout:
        def __init__(self):
            self.calls = []

        async def stop(self, *, sigkill: bool = False):
            self.calls.append(sigkill)
            if not sigkill:
                raise subprocess.TimeoutExpired("mendicant", 20)
            return -9

    class FakeSrvClean:
        async def stop(self, *, sigkill: bool = False):
            return 0

    srv = FakeSrvTimeout()
    out = await _stop_serve_safely(srv)
    assert out["sigkilled"] is True and out["clean_exit"] is False and out["returncode"] == -9
    assert srv.calls == [False, True]

    clean = await _stop_serve_safely(FakeSrvClean())
    assert clean == {"clean_exit": True, "sigkilled": False, "returncode": 0}

    class FakeSrvExternallyKilled:
        async def stop(self, *, sigkill: bool = False):
            return -9

    ext = await _stop_serve_safely(FakeSrvExternallyKilled())
    assert ext["clean_exit"] is False and ext["returncode"] == -9
