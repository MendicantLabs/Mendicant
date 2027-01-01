#!/usr/bin/env python3
"""FR-NFR-01 benchmark harness (PRD Section 13, Milestone 4 deliverable).

Builds a real SQLite WAL reference fixture (default exact Section 13 target:
1 engagement, 10,000 asset nodes, 30,000 asset edges, 50,000 exploration nodes,
120,000 exploration edges, 250,000 activity_events rows, 25,000 traffic flows)
via Alembic upgrade head + SQLAlchemy Core bulk inserts, starts a real
``mendicant serve`` subprocess against it, and measures real endpoint / engine
latencies. Every reported number comes from timed execution; nothing is stubbed.

Usage (from repo root):
  PYTHONPATH=. python scripts/benchmark_m4.py --work-dir /tmp/m4-bench \
    --out-md docs/BENCHMARKS.md --json-out docs/mendicant/benchmarks-m4.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import platform
import secrets
import sqlite3
import statistics
import subprocess
import sys
import traceback
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tests.lab.serve_harness import RunningServeProcess  # noqa: E402
from tests.m1_auth_helpers import free_port  # noqa: E402
from tests.support.mock_openai_server import MockLLMServer  # noqa: E402

DEFAULT_FIXTURE = {
    "engagements": 1,
    "asset_nodes": 10_000,
    "asset_edges": 30_000,
    "exploration_nodes": 50_000,
    "exploration_edges": 120_000,
    "activity_events": 250_000,
    "traffic_flows": 25_000,
}


def percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return round(sorted_vals[0], 3)
    pos = (len(sorted_vals) - 1) * (pct / 100.0)
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return round(sorted_vals[int(pos)], 3)
    frac = pos - lo
    return round(sorted_vals[lo] * (1 - frac) + sorted_vals[hi] * frac, 3)


def summarize_ms(samples: list[float]) -> dict[str, Any]:
    vals = sorted(float(x) for x in samples)
    if not vals:
        return {"count": 0, "min_ms": 0.0, "mean_ms": 0.0, "p50_ms": 0.0, "p95_ms": 0.0, "p99_ms": 0.0, "max_ms": 0.0}
    return {
        "count": len(vals),
        "min_ms": round(min(vals), 3),
        "mean_ms": round(statistics.fmean(vals), 3),
        "p50_ms": percentile(vals, 50),
        "p95_ms": percentile(vals, 95),
        "p99_ms": percentile(vals, 99),
        "max_ms": round(max(vals), 3),
    }


def _sid(prefix_int: int) -> str:
    # Deterministic 36-char UUID-formatted identifier strings.
    return f"00000000-0000-4000-8000-{int(prefix_int) % 10**12:012d}"


def _batches(items: list[dict[str, Any]], size: int):
    for i in range(0, len(items), size):
        yield items[i : i + size]


def fixture_plan(counts: dict[str, int]) -> dict[str, int]:
    total_exp = int(counts["exploration_nodes"])
    n_goals = max(4, total_exp // 50)
    n_intents = max(20, (total_exp * 3) // 10)
    if n_goals + n_intents >= total_exp:
        n_goals = max(1, total_exp // 10)
        n_intents = max(2, total_exp // 5)
    n_facts = total_exp - n_goals - n_intents
    return {
        "goals": n_goals,
        "intents": n_intents,
        "facts": n_facts,
        "exploration_nodes": n_goals + n_intents + n_facts,
    }


async def seed_reference_fixture(db_path: Path, counts: dict[str, int] | None = None) -> dict[str, Any]:
    """Migrate a fresh SQLite file to Alembic head and seed the reference rows."""

    from mendicant.db.base import make_engine
    from mendicant.db.migrate import upgrade_database
    from mendicant.db.models import (
        ActivityEvent,
        AssetEdge,
        AssetNode,
        Engagement,
        ExplorationEdge,
        Fact,
        Goal,
        Intent,
        TrafficInteraction,
    )

    c = dict(DEFAULT_FIXTURE)
    if counts:
        c.update({k: int(v) for k, v in counts.items() if k in c})
    plan = fixture_plan(c)

    t_seed0 = time.perf_counter()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    await asyncio.to_thread(upgrade_database, str(db_path))
    migrate_elapsed = time.perf_counter() - t_seed0

    engine = make_engine(f"sqlite+aiosqlite:///{db_path}")
    eid = "11111111-1111-4111-8111-111111111111"
    t0 = time.perf_counter()
    try:
        async with engine.begin() as conn:
            await conn.execute(
                Engagement.__table__.insert(),
                [
                    {
                        "id": eid,
                        "name": "M4 Benchmark Reference Engagement",
                        "company": "Benchmark Corp",
                        "objective": "FR-NFR-01 benchmark reference dataset",
                        "status": "draft",
                        "network_mode": "bridge_egress",
                        "scope_json": {"allowed_networks": ["10.0.0.0/8"]},
                    }
                ],
            )

        asset_ids = [_sid(1_000_000 + i) for i in range(c["asset_nodes"])]
        asset_rows = []
        for i in range(c["asset_nodes"]):
            val = f"10.{(i // 65536) % 256}.{(i // 256) % 256}.{i % 255 + 1}" if i % 2 == 0 else f"host-{i:06d}.bench.example"
            if i % 37 == 0:
                val = f"benchneedle-{i:06d}.example"
            asset_rows.append({"id": asset_ids[i], "node_type": "ip" if i % 2 == 0 else "domain", "value": val, "company": "Benchmark Corp"})
        for batch in _batches(asset_rows, 1000):
            async with engine.begin() as conn:
                await conn.execute(AssetNode.__table__.insert(), batch)

        if c["asset_edges"] and c["asset_nodes"] >= 2:
            seen_edges: set[tuple[int, int, str]] = set()
            ordered: list[tuple[int, int, str]] = []
            # Seed a chain first so most nodes are reachable from root_asset_id.
            for i in range(c["asset_nodes"] - 1):
                key = (i, i + 1, "resolves_to")
                if key not in seen_edges:
                    seen_edges.add(key)
                    ordered.append(key)
            n_as = max(1, c["asset_nodes"])
            b = 1
            # Block b maps src i -> dst (i*3 + b*7) % N: stride permutation per
            # block (gcd(3, 10000)=1) giving ~20 outgoing edges per node instead
            # of narrow ring offsets, so depth-8 CTE visits thousands of nodes.
            while len(ordered) < c["asset_edges"] and b < 3 * n_as + 2:
                for i in range(n_as):
                    key = (i, (i * 3 + b * 7) % n_as, "resolves_to")
                    if key not in seen_edges:
                        seen_edges.add(key)
                        ordered.append(key)
                    if len(ordered) >= c["asset_edges"]:
                        break
                b += 1
            edge_rows = [
                {"id": _sid(2_000_000 + idx), "src_id": asset_ids[s], "dst_id": asset_ids[d], "edge_type": et}
                for idx, (s, d, et) in enumerate(ordered[: c["asset_edges"]])
            ]
            for batch in _batches(edge_rows, 1000):
                async with engine.begin() as conn:
                    await conn.execute(AssetEdge.__table__.insert(), batch)

        goal_ids = [_sid(3_000_000 + i) for i in range(plan["goals"])]
        intent_ids = [_sid(4_000_000 + i) for i in range(plan["intents"])]
        fact_ids = [_sid(5_000_000 + i) for i in range(plan["facts"])]

        goal_rows = [{"id": goal_ids[i], "engagement_id": eid, "title": f"Recon objective {i}", "status": "open"} for i in range(plan["goals"])]
        for batch in _batches(goal_rows, 1000):
            async with engine.begin() as conn:
                await conn.execute(Goal.__table__.insert(), batch)

        intent_rows = []
        for i in range(plan["intents"]):
            intent_rows.append({
                "id": intent_ids[i],
                "engagement_id": eid,
                "instruction": f"Probe service surface index {i}",
                "status": "queued",
                "priority": 1,
                "max_attempts": 3,
            })
        for batch in _batches(intent_rows, 1000):
            async with engine.begin() as conn:
                await conn.execute(Intent.__table__.insert(), batch)

        fact_rows = []
        for i in range(plan["facts"]):
            fact_rows.append({
                "id": fact_ids[i],
                "engagement_id": eid,
                "statement": f"Service observation benchfact {i} needlebucket{i % 250} on host",
                "provenance": "agent_reported",
                "importance": 5,
            })
        for batch in _batches(fact_rows, 1000):
            async with engine.begin() as conn:
                await conn.execute(Fact.__table__.insert(), batch)

        # Exact-count exploration edges (deduplicated on endpoints + relation):
        # goal->intent spawns, intent->fact yields, fact->goal proves, fact->fact derived_from.
        id_map = {"goal": goal_ids, "intent": intent_ids, "fact": fact_ids}
        seen_exp: set[tuple[str, int, str, int, str]] = set()
        exp_tuples: list[tuple[str, int, str, int, str]] = []

        # Dense 1-hop star around hub intent_ids[0] plus 2nd-hop fact->fact links so
        # the 2-hop ego query genuinely reaches the 2,000-node cap.
        hub_fanout = min(1800, max(0, plan["facts"] - 1))
        for k in range(hub_fanout):
            tkey = ("intent", 0, "fact", k, "yields")
            seen_exp.add(tkey)
            exp_tuples.append(tkey)
        for k in range(min(hub_fanout, 900)):
            tkey2 = ("fact", k, "fact", (k + 1) % plan["facts"], "derived_from")
            if tkey2 not in seen_exp:
                seen_exp.add(tkey2)
                exp_tuples.append(tkey2)

        # Broad chain goal->intent->fact for depth traversal from root_goal_id.
        for k in range(min(plan["intents"], plan["facts"])):
            tkey = ("goal", k % plan["goals"], "intent", k, "spawns")
            if tkey not in seen_exp:
                seen_exp.add(tkey)
                exp_tuples.append(tkey)
            tkey2 = ("intent", k, "fact", k % plan["facts"], "yields")
            if tkey2 not in seen_exp:
                seen_exp.add(tkey2)
                exp_tuples.append(tkey2)

        j = 1
        max_tries = max(1000, c["exploration_edges"] * 30)
        while len(exp_tuples) < c["exploration_edges"] and j < max_tries:
            seg = j % 4
            if seg == 0:
                raw = ("goal", (j * 3) % plan["goals"], "intent", (j * 11 + 5) % plan["intents"], "spawns")
            elif seg == 1:
                raw = ("intent", (j * 7 + 1) % plan["intents"], "fact", (j * 13 + 2) % plan["facts"], "yields")
            elif seg == 2:
                raw = ("fact", (j * 5 + 3) % plan["facts"], "goal", (j * 17 + 1) % plan["goals"], "proves")
            else:
                raw = ("fact", (j * 3) % plan["facts"], "fact", (j * 29 + 7) % plan["facts"], "derived_from")
            if raw not in seen_exp:
                seen_exp.add(raw)
                exp_tuples.append(raw)
            j += 1

        exp_edge_rows = [
            {
                "id": _sid(6_000_000 + idx),
                "engagement_id": eid,
                "src_type": st,
                "src_id": id_map[st][si],
                "dst_type": dt,
                "dst_id": id_map[dt][di],
                "relation": rel,
            }
            for idx, (st, si, dt, di, rel) in enumerate(exp_tuples[: c["exploration_edges"]])
        ]
        assert len(exp_edge_rows) == c["exploration_edges"], (len(exp_edge_rows), c["exploration_edges"])
        for batch in _batches(exp_edge_rows, 1000):
            async with engine.begin() as conn:
                await conn.execute(ExplorationEdge.__table__.insert(), batch)

        # ActivityEvent.id is an integer autoincrement PK; omit id on bulk insert.
        for start in range(0, c["activity_events"], 5000):
            n = min(5000, c["activity_events"] - start)
            rows = [
                {
                    "engagement_id": eid,
                    "kind": "bench.seed",
                    "actor": "benchmark",
                    "payload": {"seq": start + k, "note": "seeded activity for graph and SSE history scale"},
                }
                for k in range(n)
            ]
            async with engine.begin() as conn:
                await conn.execute(ActivityEvent.__table__.insert(), rows)

        for start in range(0, c["traffic_flows"], 5000):
            n = min(5000, c["traffic_flows"] - start)
            rows = [
                {
                    "engagement_id": eid,
                    "method": "GET",
                    "scheme": "http",
                    "host": f"host-{(start + k) % 10000:06d}.bench.example",
                    "port": 8080,
                    "path": f"/api/v1/items/{(start + k) % 500}",
                    "status_code": 200,
                    "duration_ms": 12,
                }
                for k in range(n)
            ]
            async with engine.begin() as conn:
                await conn.execute(TrafficInteraction.__table__.insert(), rows)
    finally:
        await engine.dispose()

    seed_seconds = time.perf_counter() - t0
    # Count actual committed rows from SQLite for exact fixture accounting.
    con = sqlite3.connect(str(db_path))
    try:
        actual = {
            "engagements": int(con.execute("SELECT count(*) FROM engagements").fetchone()[0]),
            "asset_nodes": int(con.execute("SELECT count(*) FROM asset_nodes").fetchone()[0]),
            "asset_edges": int(con.execute("SELECT count(*) FROM asset_edges").fetchone()[0]),
            "goals": int(con.execute("SELECT count(*) FROM goals").fetchone()[0]),
            "intents": int(con.execute("SELECT count(*) FROM intents").fetchone()[0]),
            "facts": int(con.execute("SELECT count(*) FROM facts").fetchone()[0]),
            "exploration_nodes": sum(int(con.execute(f"SELECT count(*) FROM {t}").fetchone()[0]) for t in ("goals", "intents", "facts")),
            "exploration_edges": int(con.execute("SELECT count(*) FROM exploration_edges").fetchone()[0]),
            "activity_events": int(con.execute("SELECT count(*) FROM activity_events").fetchone()[0]),
            "traffic_flows": int(con.execute("SELECT count(*) FROM traffic_interactions").fetchone()[0]),
            "root_goal_id": goal_ids[0],
            "hub_intent_id": intent_ids[0],
            "root_asset_id": asset_ids[0],
            "anchor_asset_a": asset_ids[0],
            "anchor_asset_b": asset_ids[1],
            "engagement_id": eid,
        }
    finally:
        con.close()
    actual["seed_wall_seconds_excluding_migrate"] = round(seed_seconds, 3)
    actual["migrate_seconds"] = round(migrate_elapsed, 3)
    return actual


class TimedSSEReader:
    """Real authenticated SSE stream reader recording frame arrival monotonic/wall times."""

    def __init__(self, base_url: str, cookie: str, query: str = "", last_event_id: int | None = None) -> None:
        self.base_url = base_url
        self.cookie = cookie
        self.query = query
        self.last_event_id = last_event_id
        self.events: list[tuple[float, float, dict[str, Any]]] = []  # (perf_counter, epoch_wall, frame)
        self._client: httpx.AsyncClient | None = None
        self._resp: httpx.Response | None = None
        self._task: asyncio.Task | None = None

    async def start(self) -> "TimedSSEReader":
        self._client = httpx.AsyncClient(timeout=httpx.Timeout(10.0, read=None))
        url = f"{self.base_url}/api/events" + (f"?{self.query}" if self.query else "")
        headers = {}
        if self.last_event_id is not None:
            headers["Last-Event-ID"] = str(self.last_event_id)
        req = self._client.build_request("GET", url, cookies={"mendicant_session": self.cookie}, headers=headers)
        self._resp = await self._client.send(req, stream=True)
        if self._resp.status_code != 200:
            body = (await self._resp.aread()).decode(errors="replace")
            await self.close()
            raise RuntimeError(f"SSE connect failed HTTP {self._resp.status_code}: {body[:200]}")
        self._task = asyncio.create_task(self._read_loop())
        return self

    async def _read_loop(self) -> None:
        assert self._resp is not None
        cur: dict[str, Any] = {}
        try:
            async for line in self._resp.aiter_lines():
                if line == "":
                    if cur.get("data") is not None:
                        try:
                            parsed = json.loads(cur["data"])
                        except json.JSONDecodeError:
                            parsed = {}
                        if isinstance(parsed, dict):
                            self.events.append((time.perf_counter(), time.time(), {"event": cur.get("event", "message"), "data": parsed}))
                    cur = {}
                elif line.startswith("event:"):
                    cur["event"] = line[6:].strip()
                elif line.startswith("data:"):
                    cur["data"] = line[5:].lstrip()
        except (asyncio.CancelledError, httpx.HTTPError):
            return

    async def wait_for_fact(self, fact_id: str, timeout_s: float = 5.0, start_idx: int = 0) -> float:
        deadline = time.perf_counter() + timeout_s
        while time.perf_counter() < deadline:
            for _mono, _wall, frame in self.events[start_idx:]:
                payload = (frame.get("data") or {}).get("payload") or {}
                if payload.get("fact_id") == fact_id:
                    return float(_mono)
            await asyncio.sleep(0.002)
        raise TimeoutError(f"SSE frame for fact {fact_id} not seen within {timeout_s}s")

    async def close(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
            self._task = None
        if self._resp is not None:
            await self._resp.aclose()
            self._resp = None
        if self._client is not None:
            await self._client.aclose()
            self._client = None


def hardware_info(work_dir: Path) -> dict[str, Any]:
    model = platform.processor()
    try:
        for line in Path("/proc/cpuinfo").read_text(encoding="utf-8").splitlines():
            if line.startswith("model name"):
                model = line.split(":", 1)[1].strip()
                break
    except OSError:
        pass
    mem_kb = 0
    try:
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            if line.startswith("MemTotal:"):
                mem_kb = int(line.split()[1])
                break
    except OSError:
        pass
    fs_type = "unknown"
    try:
        best_len = -1
        for line in Path("/proc/mounts").read_text(encoding="utf-8").splitlines():
            parts = line.split()
            if len(parts) >= 3:
                mount = parts[1]
                try:
                    work_res = work_dir.resolve()
                    mnt_res = Path(mount)
                    if str(work_res).startswith(str(mnt_res)) and len(mount) > best_len:
                        best_len = len(mount)
                        fs_type = parts[2]
                except OSError:
                    continue
    except OSError:
        pass
    return {
        "platform": platform.platform(),
        "cpu_model": model,
        "cpu_count_logical": os.cpu_count(),
        "ram_total_gib": round(mem_kb / (1024 * 1024), 2),
        "filesystem": fs_type,
        "python": platform.python_version(),
    }


TARGETS = {
    "cold_start_s": 10.0,
    "graph_ego_2hop_p95_ms": 150.0,
    "global_search_p95_ms": 300.0,
    "lineage_cte_depth8_p95_ms": 200.0,
    "claim_intent_p95_ms": 40.0,
    "short_write_tx_p95_ms": 30.0,
    "sse_delivery_p95_ms": 500.0,
    "llm_first_delta_ms_max": 100.0,
}


async def _stop_serve_safely(srv: Any, admin: Any = None) -> dict[str, Any]:
    """Stop server cleanly, escalating to SIGKILL if SIGTERM window expires.

    Never lets a TimeoutExpired from cleanup mask the original benchmark error.
    """
    if admin is not None:
        try:
            await admin.aclose()
        except Exception:  # noqa: BLE001
            pass
    try:
        rc = await srv.stop(sigkill=False)
        return {
            "clean_exit": (rc == 0),
            "sigkilled": False,
            "returncode": rc,
            **({} if rc == 0 else {"note": f"server exited with non-zero code (signal { -rc if rc < 0 else 'none' }); clean_exit=False"}),
        }
    except subprocess.TimeoutExpired:
        rc = await srv.stop(sigkill=True)
        return {
            "clean_exit": False,
            "sigkilled": True,
            "returncode": rc,
            "note": "server did not exit on SIGTERM within timeout; escalated to SIGKILL",
        }


def _snapshot_partial(loc: dict[str, Any], exc: BaseException) -> dict[str, Any]:
    partial: dict[str, Any] = {
        "completed": False,
        "error": f"{type(exc).__name__}: {exc}",
        "traceback": traceback.format_exc(),
    }
    for key in ("hardware", "fixture", "cold_start_s"):
        if key in loc:
            partial[key] = loc[key]
    for key in ("ego_lat", "search_lat", "search_fact_lat", "asset_cte_lat", "exp_cte_lat", "write_lat", "sse_after_ack", "first_delta_ms"):
        vals = loc.get(key)
        if isinstance(vals, list) and vals:
            out_key = {"ego_lat": "graph_ego_2hop_partial"}.get(key, key.replace("_lat", "") + "_partial")
            partial[out_key] = summarize_ms(vals)
    return partial


def render_failure_markdown(report: dict[str, Any]) -> str:
    lines = [
        "# Mendicant Benchmark Run FAILED (no complete measurements claimed)",
        "",
        "- Completed all phases: **False**",
        f"- Error: `{report.get('error')}`",
        f"- Server shutdown: `{json.dumps(report.get('server_shutdown', {}))}`",
        "",
        "## Partial metrics observed before failure (not a complete benchmark report)",
        "",
        "```json",
        json.dumps({k: v for k, v in report.items() if k not in ("traceback", "hardware")}, indent=2)[:8000],
        "```",
        "",
        "## Traceback",
        "",
        "```text",
        str(report.get("traceback", "")),
        "```",
        "",
    ]
    return "\n".join(lines)


async def run_benchmarks(args: argparse.Namespace) -> dict[str, Any]:
    from mendicant.db.base import make_engine, session_factory as make_sf
    from mendicant.db.intent_queue import claim_intent
    from mendicant.db.tx import run_read_tx, run_write_tx
    from mendicant.graphs.exploration import asset_subtree, create_fact, exploration_descendants

    work_dir = Path(args.work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    db_path = work_dir / "benchmark.db"
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(db_path) + suffix)
        if p.exists():
            p.unlink()
    if (work_dir / "backups").exists():
        import shutil

        shutil.rmtree(work_dir / "backups")

    t_all0 = time.perf_counter()
    fixture = await seed_reference_fixture(db_path, args.counts())

    engine = make_engine(f"sqlite+aiosqlite:///{db_path}")
    sf = make_sf(engine)
    port = args.port or free_port()
    eid = fixture["engagement_id"]
    srv = RunningServeProcess(
        db_path,
        port,
        dev_local_executor=False,
        extra_env={"MENDICANT_AUTO_BACKUP_ENABLED": "0"},
    )
    admin = None
    llm_mock = None
    report: dict[str, Any] = {}

    try:
        t_boot0 = time.perf_counter()
        await srv.start(timeout_s=60.0)
        cold_start_s = round(time.perf_counter() - t_boot0, 3)

        admin, _pw = await srv.setup_admin(timeout_s=120.0)

        # 1) Graph ego 2-hop query capped at 2000 via real HTTP endpoint.
        ego_lat: list[float] = []
        ego_counts: list[int] = []
        ego_truncated_flags: list[bool] = []
        for _ in range(args.iterations):
            t0 = time.perf_counter()
            r = await admin.get(
                f"/api/tasks/{eid}/graph/exploration",
                params={"root_type": "intent", "root_id": fixture["hub_intent_id"], "max_depth": 2, "limit": 2000},
                timeout=httpx.Timeout(20.0),
            )
            dt_ms = (time.perf_counter() - t0) * 1000.0
            assert r.status_code == 200, f"graph endpoint HTTP {r.status_code}: {r.text[:200]}"
            body = r.json()
            ego_lat.append(dt_ms)
            ego_counts.append(len(body.get("nodes", [])))
            ego_truncated_flags.append(bool(body.get("truncated")))

        # 2) Global search via real HTTP /api/search (non-empty query matching assets+facts).
        search_lat: list[float] = []
        search_hits: list[int] = []
        for _ in range(args.iterations):
            t0 = time.perf_counter()
            r = await admin.get("/api/search", params={"q": "benchneedle", "limit": 20})
            dt_ms = (time.perf_counter() - t0) * 1000.0
            assert r.status_code == 200, f"search HTTP {r.status_code}: {r.text[:200]}"
            b = r.json()
            search_lat.append(dt_ms)
            search_hits.append(len(b.get("assets", [])) + len(b.get("facts", [])))

        # Also measure a selective fact phrase search for reference context.
        search_fact_lat: list[float] = []
        for _ in range(max(5, args.iterations // 2)):
            t0 = time.perf_counter()
            r = await admin.get("/api/search", params={"q": "needlebucket137", "limit": 20})
            assert r.status_code == 200
            search_fact_lat.append((time.perf_counter() - t0) * 1000.0)

        # 3) Lineage / impact CTE traversal depth <= 8 cycle-safe.
        asset_cte_lat: list[float] = []
        asset_cte_nodes = 0
        for _ in range(max(10, args.iterations // 2)):
            t0 = time.perf_counter()
            rows = await asyncio.wait_for(run_read_tx(sf, lambda s: asset_subtree(s, fixture["root_asset_id"], max_depth=8, limit=20_000)), timeout=20.0)
            asset_cte_lat.append((time.perf_counter() - t0) * 1000.0)
            asset_cte_nodes = len(rows)

        exp_cte_lat: list[float] = []
        exp_cte_nodes = 0
        for _ in range(max(10, args.iterations // 2)):
            t0 = time.perf_counter()
            rows = await asyncio.wait_for(run_read_tx(sf, lambda s: exploration_descendants(s, eid, "goal", fixture["root_goal_id"], max_depth=8)), timeout=20.0)
            exp_cte_lat.append((time.perf_counter() - t0) * 1000.0)
            exp_cte_nodes = len(rows)

        # Single-worker baseline for claim_intent (same session-per-claim pattern).
        baseline_lat: list[float] = []
        for b in range(20):
            t0 = time.perf_counter()
            async with sf() as session:
                bitem = await claim_intent(session, f"bench-baseline-{b:02d}")
            baseline_lat.append((time.perf_counter() - t0) * 1000.0)
            assert bitem is not None

        # 4) Claim intent under 24 concurrent agent tasks.
        claim_total = int(args.claim_total)
        claim_conc = int(args.claim_concurrency)
        claims_per_worker = max(1, claim_total // claim_conc)
        total_planned_claims = claim_conc * claims_per_worker

        async def _worker(widx: int) -> tuple[list[str], list[float], list[str]]:
            ids: list[str] = []
            lats: list[float] = []
            errs: list[str] = []
            for _ in range(claims_per_worker):
                t0 = time.perf_counter()
                try:
                    async with sf() as session:
                        item = await claim_intent(session, f"bench-worker-{widx:02d}")
                    lats.append((time.perf_counter() - t0) * 1000.0)
                    if item is not None:
                        ids.append(item.id)
                except Exception as exc:  # noqa: BLE001
                    lats.append((time.perf_counter() - t0) * 1000.0)
                    errs.append(f"{type(exc).__name__}: {exc}")
            return ids, lats, errs

        t_claim_start = time.perf_counter()
        results = await asyncio.gather(*(_worker(w) for w in range(claim_conc)))
        claim_wall_s = time.perf_counter() - t_claim_start
        claimed_ids = [i for r in results for i in r[0]]
        claim_lats = [x for r in results for x in r[1]]
        claim_errs = [e for r in results for e in r[2]]
        lock_errs = [e for e in claim_errs if "locked" in e.lower() or "busy" in e.lower()]
        duplicates = len(claimed_ids) - len(set(claimed_ids))

        # 5) Short domain write transaction: insert fact + 2 anchors + outbox row.
        write_lat: list[float] = []
        for i in range(max(10, args.iterations)):
            t0 = time.perf_counter()
            await run_write_tx(
                sf,
                lambda s, n=i: create_fact(
                    s,
                    engagement_id=eid,
                    statement=f"Benchmark short write transaction measurement {secrets.token_hex(6)} {n}",
                    asset_ids=[fixture["anchor_asset_a"], fixture["anchor_asset_b"]],
                    provenance="agent_reported",
                ),
            )
            write_lat.append((time.perf_counter() - t0) * 1000.0)

        # 6) SSE commit-to-browser delivery latency on real HTTP /api/events.
        con_ro = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            max_ev_id = int(con_ro.execute("SELECT COALESCE(MAX(id),0) FROM activity_events").fetchone()[0])
        finally:
            con_ro.close()
        sse_reader = await TimedSSEReader(srv.base_url, admin.cookies.get("mendicant_session", ""), query=f"engagement_id={eid}", last_event_id=max_ev_id).start()
        sse_after_ack: list[float] = []
        sse_from_dispatch: list[float] = []
        try:
            await asyncio.sleep(0.15)
            for i in range(int(args.sse_iterations)):
                marker = f"sse-timing-{i}-{secrets.token_hex(4)}"
                idx_before = len(sse_reader.events)
                t_start = time.perf_counter()
                rp = await admin.post(f"/api/tasks/{eid}/facts", json={"statement": marker, "asset_ids": [fixture["anchor_asset_a"]]})
                t_ack = time.perf_counter()
                assert rp.status_code == 200, f"fact POST HTTP {rp.status_code}: {rp.text[:200]}"
                fid = rp.json()["id"]
                t_frame = await sse_reader.wait_for_fact(fid, timeout_s=5.0, start_idx=idx_before)
                sse_after_ack.append((t_frame - t_ack) * 1000.0)
                sse_from_dispatch.append((t_frame - t_start) * 1000.0)
        finally:
            await sse_reader.close()

        # 7) >= 20 concurrent SSE tabs without blocking agent commits.
        sse_clients = int(args.sse_clients)
        con_ro = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            max_ev_id2 = int(con_ro.execute("SELECT COALESCE(MAX(id),0) FROM activity_events").fetchone()[0])
        finally:
            con_ro.close()
        multi_readers = await asyncio.gather(
            *(
                TimedSSEReader(srv.base_url, admin.cookies.get("mendicant_session", ""), query=f"engagement_id={eid}", last_event_id=max_ev_id2).start()
                for _ in range(sse_clients)
            )
        )
        multi_post_lat: list[float] = []
        nonblock_ok = True
        try:
            await asyncio.sleep(0.3)
            for i in range(20):
                t0 = time.perf_counter()
                rp = await admin.post(f"/api/tasks/{eid}/facts", json={"statement": f"fanout check {i} {secrets.token_hex(4)}"})
                multi_post_lat.append((time.perf_counter() - t0) * 1000.0)
                if rp.status_code != 200:
                    nonblock_ok = False
            await asyncio.sleep(0.5)
            min_seen = min(sum(1 for _, _, fr in rd.events if fr.get("event") == "fact.recorded") for rd in multi_readers)
            if min_seen < 20:
                nonblock_ok = False
        finally:
            await asyncio.gather(*(rd.close() for rd in multi_readers), return_exceptions=True)

        # 8) LLM streaming first-delta forwarding from provider SSE write to browser SSE.
        llm_mock = MockLLMServer()
        llm_mock.responder = lambda proto, body: {
            "content": " ".join(f"tok{i}" for i in range(60)),
            "finish_reason": "stop",
            "__delay_s": 0.02,
        }
        first_delta_ms: list[float] = []
        post_to_delta_ms: list[float] = []
        try:
            prof = await admin.post(
                "/api/llm-profiles",
                json={
                    "name": "M4 Benchmark Mock Stream",
                    "provider": "custom",
                    "provider_type": "openai_compatible",
                    "protocol": "openai",
                    "model": "mock-stream-model",
                    "base_url": llm_mock.base_url,
                    "api_key": "sk-mock-bench-key-not-secret",
                    "max_tokens": 1024,
                    "context_window_k": 32,
                    "timeout_s": 30.0,
                    "enabled": True,
                },
            )
            assert prof.status_code in (200, 201), prof.text[:200]
            pid = prof.json()["id"]
            cs = await admin.post("/api/chat/sessions", json={"title": "Bench chat", "mode": "guided", "llm_profile_id": pid})
            assert cs.status_code == 200, cs.text[:200]
            sid = cs.json()["id"]
            chat_reader = await TimedSSEReader(srv.base_url, admin.cookies.get("mendicant_session", ""), query=f"session_id={sid}").start()
            try:
                for _ in range(int(args.llm_runs)):
                    before_chunks = len(llm_mock.chunk_times)
                    idx_before = len(chat_reader.events)
                    t0_wall = time.time()
                    t0_mono = time.perf_counter()
                    rr = await admin.post(f"/api/chat/sessions/{sid}/messages", json={"content": "Stream benchmark tokens please."})
                    assert rr.status_code == 202, rr.text[:200]
                    deadline = time.perf_counter() + 15.0
                    first_delta_wall = None
                    first_delta_mono = None
                    while time.perf_counter() < deadline:
                        for _m, w, fr in chat_reader.events[idx_before:]:
                            if fr.get("event") == "chat.delta_batch":
                                delta = str(((fr.get("data") or {}).get("payload") or {}).get("text_delta") or "")
                                if delta.strip() and w >= t0_wall:
                                    first_delta_wall = w
                                    first_delta_mono = _m
                                    break
                        if first_delta_wall is not None:
                            break
                        await asyncio.sleep(0.002)
                    if first_delta_wall is not None and len(llm_mock.chunk_times) > before_chunks:
                        provider_first_chunk = llm_mock.chunk_times[before_chunks]
                        first_delta_ms.append((first_delta_wall - provider_first_chunk) * 1000.0)
                        post_to_delta_ms.append((first_delta_mono - t0_mono) * 1000.0)
                    # Wait for this run to fully complete before next timed run.
                    run_done_deadline = time.perf_counter() + 15.0
                    while time.perf_counter() < run_done_deadline:
                        if any(fr.get("event") == "chat.run_completed" for _, _, fr in chat_reader.events[idx_before:]):
                            break
                        await asyncio.sleep(0.02)
                    await asyncio.sleep(0.1)
            finally:
                await chat_reader.close()
        finally:
            llm_mock.stop()
            llm_mock = None

        report = {
            "observed_at": datetime.now(timezone.utc).isoformat(),
            "hardware": hardware_info(work_dir),
            "fixture": fixture,
            "cold_start_s": cold_start_s,
            "cold_start_note": "Real host `python -m mendicant serve` subprocess start on pre-migrated seeded SQLite DB to HTTP 200 /api/ready (200 ms poll interval). Not a Docker container start because this sandbox has no Docker daemon.",
            "graph_ego_2hop": {**summarize_ms(ego_lat), "avg_nodes_returned": round(statistics.fmean(ego_counts), 1), "truncated_responses": sum(1 for f in ego_truncated_flags if f)},
            "global_search": {**summarize_ms(search_lat), "avg_top_hits_returned": round(statistics.fmean(search_hits), 1)},
            "global_search_fact_query": summarize_ms(search_fact_lat),
            "lineage_cte_asset_depth8": {**summarize_ms(asset_cte_lat), "avg_nodes_returned": asset_cte_nodes},
            "lineage_cte_exploration_depth8": {**summarize_ms(exp_cte_lat), "avg_nodes_returned": exp_cte_nodes},
            "claim_intent_single_worker_baseline": summarize_ms(baseline_lat),
            "claim_intent_24_concurrent": {
                **summarize_ms(claim_lats),
                "concurrency": claim_conc,
                "claims_attempted": total_planned_claims,
                "claims_succeeded_nonnull": len(claimed_ids),
                "distinct_intent_ids_claimed": len(set(claimed_ids)),
                "duplicate_claims": duplicates,
                "lock_errors_after_retries": len(lock_errs),
                "other_errors": len(claim_errs) - len(lock_errs),
                "wall_seconds": round(claim_wall_s, 3),
                "sample_errors": claim_errs[:5],
            },
            "short_write_tx": summarize_ms(write_lat),
            "sse_delivery": {
                "after_post_ack": summarize_ms(sse_after_ack),
                "from_post_dispatch": summarize_ms(sse_from_dispatch),
                "note": "Measures client monotonic receipt of fact.recorded SSE frame minus receipt of POST /facts response (post-commit) [primary], and minus start of POST dispatch [includes HTTP POST duration]. Same-process EventBroker notified by transactional outbox.",
            },
            "sse_concurrent_clients": {
                "clients_connected": len(multi_readers),
                "nonblocking_verified": nonblock_ok,
                "post_write_latency": summarize_ms(multi_post_lat),
            },
            "llm_first_delta": {
                **summarize_ms(first_delta_ms),
                "runs_completed": len(first_delta_ms),
                "runs_requested": int(args.llm_runs),
                "post_dispatch_to_delta": summarize_ms(post_to_delta_ms),
                "note": "Time from MockLLMServer first SSE chunk write timestamp (recorded inside mock _send_sse via time.time()) to browser SSE client receipt of first chat.delta_batch frame (time.time()). Cross-process shared CLOCK_MONOTONIC-independent wall clock on same host.",
            },
            "total_wall_seconds": round(time.perf_counter() - t_all0, 3),
        }
        report["targets_eval"] = evaluate_targets(report)
        report["completed"] = True
    except Exception as exc:  # noqa: BLE001 - recorded in report and re-raised cleanly
        report = _snapshot_partial(locals(), exc)
    finally:
        report["server_shutdown"] = await _stop_serve_safely(srv, admin=admin)
        await engine.dispose()

    if report.get("completed") is not True:
        if args.json_out:
            Path(args.json_out).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        if args.out_md:
            Path(args.out_md).write_text(render_failure_markdown(report), encoding="utf-8")
        raise RuntimeError(f"benchmark did not complete: {report.get('error')}")
    return report


def evaluate_targets(report: dict[str, Any]) -> dict[str, Any]:
    claim = report["claim_intent_24_concurrent"]
    conc = report["sse_concurrent_clients"]
    llm = report["llm_first_delta"]
    checks = [
        {
            "name": "Cold process start to /api/ready (proxy for container start)",
            "target": "cold start < 10 s",
            "observed": f"{report['cold_start_s']:.3f} s",
            "pass": report["cold_start_s"] < TARGETS["cold_start_s"],
        },
        {
            "name": "Graph API subgraph ego 2 hops (limit 2000)",
            "target": "p95 < 150 ms",
            "observed": f"p95 {report['graph_ego_2hop']['p95_ms']:.3f} ms (p50 {report['graph_ego_2hop']['p50_ms']:.3f} ms, avg {report['graph_ego_2hop']['avg_nodes_returned']} nodes, truncated responses {report['graph_ego_2hop']['truncated_responses']})",
            "pass": report["graph_ego_2hop"]["p95_ms"] < TARGETS["graph_ego_2hop_p95_ms"],
        },
        {
            "name": "Global search /api/search (benchneedle query)",
            "target": "p95 < 300 ms",
            "observed": f"p95 {report['global_search']['p95_ms']:.3f} ms (p50 {report['global_search']['p50_ms']:.3f} ms)",
            "pass": report["global_search"]["p95_ms"] < TARGETS["global_search_p95_ms"],
        },
        {
            "name": "Lineage/impact CTE depth <= 8 cycle-safe (asset graph, 10k/30k)",
            "target": "p95 < 200 ms",
            "observed": f"p95 {report['lineage_cte_asset_depth8']['p95_ms']:.3f} ms (p50 {report['lineage_cte_asset_depth8']['p50_ms']:.3f} ms, avg {report['lineage_cte_asset_depth8']['avg_nodes_returned']} nodes)",
            "pass": report["lineage_cte_asset_depth8"]["p95_ms"] < TARGETS["lineage_cte_depth8_p95_ms"],
        },
        {
            "name": "claim_intent under 24 concurrent agent tasks",
            "target": "p95 < 40 ms, 0 lock errors, 0 duplicate claims",
            "observed": (
                f"p95 {claim['p95_ms']:.3f} ms (p50 {claim['p50_ms']:.3f} ms), lock errors {claim['lock_errors_after_retries']}, "
                f"duplicate claims {claim['duplicate_claims']}, claimed {claim['claims_succeeded_nonnull']}/{claim['claims_attempted']}"
            ),
            "pass": (
                claim["p95_ms"] < TARGETS["claim_intent_p95_ms"]
                and claim["lock_errors_after_retries"] == 0
                and claim["duplicate_claims"] == 0
                and claim["claims_succeeded_nonnull"] == claim["claims_attempted"]
            ),
        },
        {
            "name": "Short domain write tx (fact + 2 anchors + outbox row)",
            "target": "p95 < 30 ms",
            "observed": f"p95 {report['short_write_tx']['p95_ms']:.3f} ms (p50 {report['short_write_tx']['p50_ms']:.3f} ms)",
            "pass": report["short_write_tx"]["p95_ms"] < TARGETS["short_write_tx_p95_ms"],
        },
        {
            "name": "SSE delivery latency commit-ack to SSE frame",
            "target": "p95 < 500 ms",
            "observed": (
                f"p95 {report['sse_delivery']['after_post_ack']['p95_ms']:.3f} ms (p50 {report['sse_delivery']['after_post_ack']['p50_ms']:.3f} ms); "
                f"from POST dispatch p95 {report['sse_delivery']['from_post_dispatch']['p95_ms']:.3f} ms"
            ),
            "pass": report["sse_delivery"]["after_post_ack"]["p95_ms"] < TARGETS["sse_delivery_p95_ms"],
        },
        {
            "name": "Concurrent SSE clients >= 20 tabs without blocking commits",
            "target": ">= 20 tabs non-blocking",
            "observed": f"{conc['clients_connected']} SSE clients, nonblocking_verified={conc['nonblocking_verified']}, write p95 {conc['post_write_latency']['p95_ms']:.3f} ms",
            "pass": conc["clients_connected"] >= 20 and bool(conc["nonblocking_verified"]),
        },
        {
            "name": "LLM streaming first delta from provider SSE chunk to UI SSE",
            "target": "< 100 ms",
            "observed": (
                f"max {llm['max_ms']:.3f} ms, mean {llm['mean_ms']:.3f} ms over {llm['runs_completed']}/{llm['runs_requested']} runs"
            ),
            "pass": llm["runs_completed"] >= 1 and llm["max_ms"] < TARGETS["llm_first_delta_ms_max"],
        },
    ]
    return {"all_pass": all(c["pass"] for c in checks), "checks": checks}


def render_markdown(report: dict[str, Any]) -> str:
    hw = report["hardware"]
    fx = report["fixture"]
    lines = [
        "# Mendicant FR-NFR-01 Benchmark Report (Milestone 4)",
        "",
        f"Generated: {report['observed_at']}",
        "",
        "All numbers below are real observed measurements produced by `scripts/benchmark_m4.py` against a real",
        "Alembic-migrated SQLite WAL database and a real `mendicant serve` subprocess (plus a local mock OpenAI SSE",
        "provider for the streaming metric). No numbers are extrapolated or hand-estimated. Metrics that miss a",
        "Section 13 target are reported explicitly as `DEVIATION` rather than being hidden.",
        "",
        "## Environment and fixture",
        "",
        f"- Platform: {hw['platform']}; Python {hw['python']}",
        f"- CPU: {hw['cpu_model']} ({hw['cpu_count_logical']} logical CPUs); RAM: {hw['ram_total_gib']} GiB",
        f"- Working directory filesystem type: `{hw['filesystem']}` (note: benchmark storage is this sandbox's filesystem, not necessarily an NVMe SSD on your production host)",
        f"- CPU contention caveat: this environment exposes only {hw['cpu_count_logical']} logical CPUs. Tail latencies under 24-way concurrent claim bursts and full 2,000-node JSON serialization are measured on this small shared sandbox, not on a multi-core NVMe production server.",
        f"- Seeded rows: {fx['engagements']} engagement, {fx['asset_nodes']:,} asset nodes, {fx['asset_edges']:,} asset edges, {fx['exploration_nodes']:,} exploration nodes ({fx['goals']:,} goals + {fx['intents']:,} intents + {fx['facts']:,} facts), {fx['exploration_edges']:,} exploration edges, {fx['activity_events']:,} `activity_events` rows, {fx['traffic_flows']:,} traffic flows",
        f"- Fixture seed time: {fx['seed_wall_seconds_excluding_migrate']}s (plus Alembic upgrade {fx['migrate_seconds']}s); total benchmark wall time {report['total_wall_seconds']}s",
        "",
        "## Target summary",
        "",
        "| Operation | Target | Observed | Result |",
        "| --- | --- | --- | --- |",
    ]
    for c in report["targets_eval"]["checks"]:
        status = "PASS" if c["pass"] else "DEVIATION"
        lines.append(f"| {c['name']} | {c['target']} | {c['observed']} | {status} |")
    lines += [
        "",
        f"Overall FR-NFR-01 target summary: **{'ALL TARGETS MET' if report['targets_eval']['all_pass'] else 'ONE OR MORE TARGET DEVIATIONS (see rows above)'}**.",
        "",
        "## Detailed latency distributions (ms)",
        "",
        "| Metric | n | p50 | p95 | p99 | mean | min | max |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for label, key in [
        ("Graph ego 2-hop HTTP", "graph_ego_2hop"),
        ("Global search HTTP (`benchneedle`)", "global_search"),
        ("Global search HTTP (`needlebucket137` fact query)", "global_search_fact_query"),
        ("Asset CTE depth<=8 (cycle-safe)", "lineage_cte_asset_depth8"),
        ("Exploration lineage CTE depth<=8", "lineage_cte_exploration_depth8"),
        ("claim_intent 24 workers", "claim_intent_24_concurrent"),
        ("Short write tx (fact + 2 anchors + outbox)", "short_write_tx"),
        ("LLM first delta (provider chunk -> UI SSE)", None),
    ]:
        d = report["llm_first_delta"] if key is None else report[key]
        lines.append(f"| {label} | {d['count']} | {d['p50_ms']:.3f} | {d['p95_ms']:.3f} | {d['p99_ms']:.3f} | {d['mean_ms']:.3f} | {d['min_ms']:.3f} | {d['max_ms']:.3f} |")
    sd = report["sse_delivery"]["after_post_ack"]
    fd = report["sse_delivery"]["from_post_dispatch"]
    lines += [
        f"| SSE delivery after POST commit-ack | {sd['count']} | {sd['p50_ms']:.3f} | {sd['p95_ms']:.3f} | {sd['p99_ms']:.3f} | {sd['mean_ms']:.3f} | {sd['min_ms']:.3f} | {sd['max_ms']:.3f} |",
        f"| SSE delivery from POST dispatch (upper bound) | {fd['count']} | {fd['p50_ms']:.3f} | {fd['p95_ms']:.3f} | {fd['p99_ms']:.3f} | {fd['mean_ms']:.3f} | {fd['min_ms']:.3f} | {fd['max_ms']:.3f} |",
        "",
        "## Methodology and honest caveats",
        "",
        f"- **Cold start:** {report['cold_start_note']}",
        f"- **Graph ego query:** HTTP GET `/api/tasks/{{id}}/graph/exploration?root_type=intent&max_depth=2&limit=2000` against hub intent; average returned nodes = {report['graph_ego_2hop']['avg_nodes_returned']}, responses hitting 2,000-node truncation cap = {report['graph_ego_2hop']['truncated_responses']}/{report['graph_ego_2hop']['count']}.",
        "- **Global search implementation note:** PRD FR-NFR-01 describes search across FTS facts, assets, findings, and traffic index. Current `/api/search` implementation runs SQL `LIKE '%term%'` queries over asset values, non-retracted fact statements, and finding titles (traffic flows are NOT searched, and FTS5 is NOT used on this endpoint). Latency above is measured against that real endpoint implementation.",
        f"- **Claim concurrency:** single-worker sequential baseline p50/p95 = {report['claim_intent_single_worker_baseline']['p50_ms']:.3f}/{report['claim_intent_single_worker_baseline']['p95_ms']:.3f} ms; 24 concurrent async workers calling real `claim_intent` on file-backed SQLite WAL; distinct IDs verified = {report['claim_intent_24_concurrent']['distinct_intent_ids_claimed']}, duplicate claims = {report['claim_intent_24_concurrent']['duplicate_claims']}.",
        f"- **SSE delivery:** {report['sse_delivery']['note']}",
        f"- **Concurrent SSE tabs:** {report['sse_concurrent_clients']['clients_connected']} concurrent authenticated SSE streams held open while executing 20 sequential HTTP fact-write POSTs; all 20 events observed on every stream = {report['sse_concurrent_clients']['nonblocking_verified']}.",
        f"- **LLM first delta:** {report['llm_first_delta']['note']} The mock provider streams 60 small chunks with 20ms spacing, so token generation is deterministic; this measures Mendicant's provider-to-SSE forwarding path, not real model token generation speed. Post-dispatch-to-first-delta p50 = {report['llm_first_delta']['post_dispatch_to_delta']['p50_ms']} ms.",
        "",
        "## Reproduce",
        "",
        "```bash",
        "PYTHONPATH=. python scripts/benchmark_m4.py --work-dir /tmp/m4-bench \\",
        "  --out-md docs/BENCHMARKS.md --json-out docs/mendicant/benchmarks-m4.json",
        "```",
        "",
    ]
    return "\n".join(lines)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--work-dir", default="/tmp/mendicant-m4-bench")
    p.add_argument("--port", type=int, default=0)
    p.add_argument("--iterations", type=int, default=60)
    p.add_argument("--sse-iterations", type=int, default=40)
    p.add_argument("--sse-clients", type=int, default=25)
    p.add_argument("--claim-concurrency", type=int, default=24)
    p.add_argument("--claim-total", type=int, default=480)
    p.add_argument("--llm-runs", type=int, default=5)
    p.add_argument("--asset-nodes", type=int, default=DEFAULT_FIXTURE["asset_nodes"])
    p.add_argument("--asset-edges", type=int, default=DEFAULT_FIXTURE["asset_edges"])
    p.add_argument("--exploration-nodes", type=int, default=DEFAULT_FIXTURE["exploration_nodes"])
    p.add_argument("--exploration-edges", type=int, default=DEFAULT_FIXTURE["exploration_edges"])
    p.add_argument("--activity-events", type=int, default=DEFAULT_FIXTURE["activity_events"])
    p.add_argument("--traffic-flows", type=int, default=DEFAULT_FIXTURE["traffic_flows"])
    p.add_argument("--out-md", default="")
    p.add_argument("--json-out", default="")
    p.add_argument("--from-json", default="", help="Render --out-md from an existing benchmark JSON without re-running")
    return p.parse_args(argv)


def _attach_counts(ns: argparse.Namespace) -> argparse.Namespace:
    ns.counts = lambda: {  # type: ignore[attr-defined]
        "asset_nodes": ns.asset_nodes,
        "asset_edges": ns.asset_edges,
        "exploration_nodes": ns.exploration_nodes,
        "exploration_edges": ns.exploration_edges,
        "activity_events": ns.activity_events,
        "traffic_flows": ns.traffic_flows,
    }
    return ns


def main(argv: list[str] | None = None) -> int:
    raw = parse_args(argv)
    if raw.from_json:
        data = json.loads(Path(raw.from_json).read_text(encoding="utf-8"))
        if raw.out_md:
            Path(raw.out_md).write_text(render_markdown(data), encoding="utf-8")
        print(json.dumps({"rendered_from": raw.from_json, "all_pass": data["targets_eval"]["all_pass"]}))
        return 0
    ns = _attach_counts(raw)
    try:
        report = asyncio.run(run_benchmarks(ns))
    except RuntimeError as exc:
        print(json.dumps({"completed": False, "error": str(exc), "report_files_written": True}), file=sys.stderr)
        return 1
    if ns.out_md:
        Path(ns.out_md).write_text(render_markdown(report), encoding="utf-8")
    if ns.json_out:
        Path(ns.json_out).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    summary = {c["name"]: ("PASS" if c["pass"] else "DEVIATION") for c in report["targets_eval"]["checks"]}
    print(json.dumps({"all_pass": report["targets_eval"]["all_pass"], "results": summary, "cold_start_s": report["cold_start_s"]}, indent=2))
    # Benchmark harness exits 0 on completed measurement even with target deviations
    # (PRD M4 allows documented measured deviations). Pass --fail-on-deviation via code API.
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
